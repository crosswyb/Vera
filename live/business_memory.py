"""Personal meeting knowledge and its source-bound learning and use permissions."""

import bisect
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import weakref
from collections import Counter
from contextlib import closing, nullcontext
from datetime import date, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, ValidationError, field_validator

from live.detection import utterance_spans
from live.memory_learning_quality import (
    CHAPTER_CHARS, DIRECT_MAX_EVIDENCE, DIRECT_MEETING_CHARS,
    MAX_CANDIDATES, MEMORY_EVOLUTION_V2_ENV, QUALITY_REVISION, REVIEW_CONTEXT_RADIUS, REVIEW_INPUT_CHARS,
    REVIEW_MAX_FINAL_CUES, REVIEW_PIPELINE, SUMMARY_WAIT_SECONDS, V11_CONTEXT_MAX_BYTES,
    V11_CONTEXT_MAX_CANDIDATES, V11_REVIEW_PIPELINE, V11_SCHEMA_VERSION,
    confirmed_order_correction, confirmed_replacement, contains_credential_instruction, direct_surface_conflict,
    group_learning_topics, is_ephemeral_relative_todo, is_memory_evolution_v2_enabled, missing_prerequisite,
    current_order_conflict, reversed_steps, surface_conflict,
)
from live.memory_preferences import folded, mentions
from live.memory_read_model import build_memory_overview
from live.source_reader import relevance_terms
from live.store import (
    LiveError,
    WB_SEG_FILE_ORDER_WHERE,
    WB_SEG_REORDERED_MID_EXPR,
    WB_SEG_REORDERED_WHERE,
    require,
)
from live.workbench_contracts import Contract, has_consent_receipt


class LearningPaused(LiveError):
    """The meeting gate returned the lease to the queue before sending."""


from live.local_files import FINISHED_MEMORY_ASK_DISABLE_ENV, validate_finished_memory_ask_env


_SETTINGS = "wb_business_memory_settings"
_SOURCE = "wb_business_memory_source"
_JOB = "wb_business_memory_job"
_ENTRY = "wb_business_memory_entry"
_FACT = "wb_memory_fact"
_ISSUE = "wb_memory_issue"
_LOOKUP = "wb_memory_lookup"
_FACT_JOB = "wb_memory_fact_job"
_CONTROL = "wb_memory_control"
_V31_KINDS = (_FACT, _ISSUE, _LOOKUP, _FACT_JOB, _CONTROL)
_MEETING_REF_SENTINEL = "\x00meeting"
_MAX_VIEW_CACHE_ENTRIES = 4
_MAX_HOTWORDS_CACHE_ENTRIES = 32
_MEMORY_EPOCH_TRIGGERS = tuple(
    f"trg_bm_{family}_{event}"
    for family in ("seg_ref_dirty", "epoch_meta", "epoch_meeting", "epoch_seg", "epoch_v2")
    for event in ("ins", "upd", "del")
)
_MEMORY_EPOCH_SQL = f"""
    SELECT token FROM wb_business_memory_epoch WHERE id=1 AND
        (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='records'
         AND name IN ({",".join("?" for _ in _MEMORY_EPOCH_TRIGGERS)})) = {len(_MEMORY_EPOCH_TRIGGERS)}
"""
_SEG_EPOCH_TRIGGERS = ("trg_bm_seg_epoch_ins", "trg_bm_seg_epoch_upd", "trg_bm_seg_epoch_del")
_SEG_META_TRIGGERS = ("trg_wb_seg_meta_ins_v5", "trg_wb_seg_meta_upd_v5", "trg_wb_seg_meta_del_v5")
_VIEW_RECORD_TRIGGERS = _MEMORY_EPOCH_TRIGGERS + _SEG_META_TRIGGERS
_VIEW_CACHE_EPOCHS_SQL = f"""
    SELECT m.token, s.token
    FROM wb_business_memory_epoch AS m
    JOIN wb_bm_seg_epoch AS s ON s.id=1
    WHERE m.id=1
      AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='records'
           AND name IN ({",".join("?" for _ in _VIEW_RECORD_TRIGGERS)})) = {len(_VIEW_RECORD_TRIGGERS)}
      AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='wb_segment_meta'
           AND name IN ({",".join("?" for _ in _SEG_EPOCH_TRIGGERS)})) = {len(_SEG_EPOCH_TRIGGERS)}
"""
_VIEW_CACHE_EPOCHS_PARAMS = _VIEW_RECORD_TRIGGERS + _SEG_EPOCH_TRIGGERS
_SEG_STATS_EPOCH_SQL = f"""
    SELECT token FROM wb_bm_seg_epoch WHERE id=1
      AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='records'
           AND name IN ({",".join("?" for _ in _SEG_META_TRIGGERS)})) = {len(_SEG_META_TRIGGERS)}
      AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='wb_segment_meta'
           AND name IN ({",".join("?" for _ in _SEG_EPOCH_TRIGGERS)})) = {len(_SEG_EPOCH_TRIGGERS)}
"""
_SEG_STATS_EPOCH_PARAMS = _SEG_META_TRIGGERS + _SEG_EPOCH_TRIGGERS
_UNSET = object()
_NON_ASCII_NON_CJK_RE = re.compile(r"[^\x00-\x7f\u4e00-\u9fff]")
# Non-content receipts for finished artifacts. These never grant access to original meetings.
_ARTIFACT_SOURCE = "wb_memory_artifact_source"
_ARTIFACT_REVOKED = "wb_memory_artifact_revoked"
_FORGOTTEN = "wb_business_memory_forgotten"
_FINAL_DECISION_CUE = re.compile(
    r"最终(?:确认|决定|定为)|(?:那|就)按.{1,30}(?:执行|办理)|"
    r"大家照办|就这么定|(?:大家|各位)(?:就)?(?:按|照).{1,30}(?:走|执行|办)"
)
_REVIEW_AMENDMENTS_RE = re.compile(
    r"改口|顺序反|前面说反|推翻|刚才.{0,28}(?:改|错|反|不算|最终)|"
    r"(?:前面|之前|原先).{0,28}(?:不再|作废|不用|改为|改成)|"
    r"(?:最终|实际).{0,20}(?:改为|改成)|更正一下"
)
_REVIEW_CUE_RE = re.compile(_REVIEW_AMENDMENTS_RE.pattern + "|" + _FINAL_DECISION_CUE.pattern)
_REVIEW_CUE_ANCHOR_RE = re.compile(
    r"改口|顺序反|前面说反|推翻|刚才|前面|之前|原先|改为|改成|更正一下|最终|那按|就按|照办|就这么定|大家|各位"
)
_ASCII_TERM_RE = re.compile(r"[\x00-\x7f]+")
_HAS_NUM_OP_RE = re.compile(r"[<>≤≥=+%\d]")
_MODEL_ERROR = {"request_failed", "outcome_unknown", "interrupted", "stopped", "invalid_output", "review_limit"}
_SCOPED_RETRY_ERRORS = _MODEL_ERROR | {"retry_authorization_changed", "evidence_unavailable", "collection_limit"}
_MAX_CONTEXT_CHARS = 900
_MAX_INPUT_CHARS = 12000
_MAX_BATCH_SEGMENTS = 24
_TOPIC_BATCH_SEGMENTS = 80
_TOPIC_SCAN_CHARS = 22000
_MAX_REVIEW_TOPICS = 12
_LEARNING_CONTEXT_SEGMENTS = 3
_LEARNING_CONTEXT_CHARS = 1500
_LEARNING_REVISION = 3
MAX_LEARNING_ENTRIES = 12
LEARNING_QUOTE_LIMIT = 500
_HISTORY_SCAN_PAGE = 24
_MATCH_SECONDS = 0.035
_LEASE_SECONDS = 180
_MAX_MATCH_CANDIDATES = 48
_MAX_MATCH_ENTRIES = 3
_MAX_RECALL_CANDIDATES = 192
_MAX_RECALL_MEETINGS = 4
_MAX_RECALL_ANCHORS = 4
_RECALL_COMMON_BIGRAMS = frozenset({
    "怎么", "如何", "什么", "哪些", "时候", "可以", "需要", "应该", "是否", "有没有",
    "规则", "口径", "方法", "方式", "做法", "定成", "核验", "验收", "确认", "决定",
    "项目", "问题", "会议", "讨论", "方案", "要求", "条件", "标准", "情况", "进行",
    "处理", "安排", "计划",
})
_CORRECTED_TERM_STOP_CHARS = frozenset(
    "不没是的了有在这那为和与或就都也很太更最先再才只还把被让给从到向按对于用光要能会可去来上中下大小多少前后左右"
)


def _recall_query_terms(text):
    return {
        term for term in relevance_terms(text)
        if len(term) >= 2 and term not in _RECALL_COMMON_BIGRAMS
    }


def _mentions_fast(text, term):
    t = folded(term)
    if not t or t not in text:
        return False
    return mentions(text, t)


def _recall_match(entry, context, query_terms):
    """Score a memory entry against the question; returns (score, term_alias_hit)."""
    subject = (entry.get("subject") or "").strip()
    key_and_aliases = [word for word in (entry["key"], *entry["aliases"]) if len(word.strip()) >= 2]
    names = [word for word in (subject, *key_and_aliases) if len(word.strip()) >= 2]
    term_hit = entry["kind"] == "term" and any(_mentions_fast(context, word) for word in names)
    direct = 0
    if any(_mentions_fast(context, word) for word in key_and_aliases):
        direct += 8
    if len(subject) >= 2 and _mentions_fast(context, subject):
        direct += 8
    entry_text = " ".join(filter(None, (subject, entry.get("key"), entry.get("scope"), entry.get("text"), *entry["aliases"])))
    overlap = len(query_terms & _recall_query_terms(folded(entry_text)))
    if direct >= 8 or overlap >= 2:
        return direct + overlap * 2, term_hit
    return 0, False
_NEGATED = re.compile(r"不(?:得|再|能|用|适用|计|看|以|需要|达到|作为|包含|按|满足)|无需|无须|未(?:达到|满足)|\b(?:must not|does not|never)\b")
_UNRESOLVED_REFERENCE = re.compile(
    r"我方|对方|咱们|咱方|贵方|你们|他们|这件事|这(?:个|一)事项|那件事|"
    r"由(?:该|本)(?:项目|试点|事项)主导方(?:负责|牵头)|\b(?:our side|the other side)\b", re.IGNORECASE
)
_MEETING_SPECIFIC_SCOPE = re.compile(r"^(?:本次|本场|这次|这场|仅本次|仅本场|this (?:meeting|session|demo)\b)")
_TYPED_EQUIPMENT_COUNT = re.compile(
    r"(\d+|[零一二两三四五六七八九十百千万]+)\s*(台|套)\s*(虚拟机|物理机|裸金属服务器|服务器|主机|容器)"
)
_MODEL_CODE = r"[a-z]{1,12}[-_]?[0-9][a-z0-9_-]{0,19}"
_EQUIPMENT_IDENTIFIER = re.compile(rf"(?<![a-z0-9_-]){_MODEL_CODE}(?![a-z0-9_-])")
_MODEL_COUNT = re.compile(
    rf"(?<![a-z0-9_-])(?P<model>{_MODEL_CODE})(?![a-z0-9_-])\s*(?:型(?:号)?\s*)?"
    r"(?:设备\s*)?(?:数量\s*)?(?:共|为|有|使用|采用|用|[:：=])?\s*(?P<count>\d+|[零一二两三四五六七八九十百]+)\s*(?P<unit>[台套])"
    rf"|(?P<preceding_count>\d+|[零一二两三四五六七八九十百]+)\s*(?P<preceding_unit>[台套])\s*(?P<following_model>{_MODEL_CODE})(?![a-z0-9_-])"
)
_COUNT_CHANGE_CUE = re.compile(r"最终(?:确认|改为|定为)|(?:确认|决定|改为|改成|调整为|变更为|定为)(?:使用|采用)?|使用|采用")
_MEASURED_QUANTITY = re.compile(
    r"(大于等于|小于等于|不低于|不高于|不少于|不超过|低于|高于|超过|小于|大于|等于|至少|至多|[<>≤≥=]{1,2})?"
    r"\s*(-?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?)\s*"
    r"(毫克每升|微克每升|克每升|毫克/升|微克/升|克/升|(?:[mMμµ])?g/[a-zA-Z0-9]+|"
    r"兆帕|千帕|帕|[mM][pP][aA]|[kK][pP][aA]|[pP][aA]|摄氏度|°[cC]|℃|毫升|升|千克|毫克|微克|克|公斤|吨|%)"
    r"(?![a-zA-Z/])"
)
_RELATION_EQUIV = {
    "超过": ">", "高于": ">", "大于": ">", ">": ">",
    "低于": "<", "小于": "<", "<": "<",
    "不低于": "≥", "不少于": "≥", "至少": "≥", "大于等于": "≥", ">=": "≥", "≥": "≥",
    "不高于": "≤", "不超过": "≤", "至多": "≤", "小于等于": "≤", "<=": "≤", "≤": "≤",
    "等于": "=", "=": "=", "==": "=",
}
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMERAL = re.compile(r"[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?")
_COMPARISON_EXPR = re.compile(
    r"(大于等于|小于等于|不低于|不高于|不少于|不超过|低于|高于|超过|小于|大于|等于|至少|至多|[<>≤≥=]{1,2})"
    r"\s*(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?)"
)
_CONCENTRATION_UNIT_SPELLINGS = {
    "mg/l": "毫克每升", "mg/L": "毫克每升", "毫克/升": "毫克每升",
    "μg/l": "微克每升", "μg/L": "微克每升", "微克/升": "微克每升",
    "g/l": "克每升", "g/L": "克每升", "克/升": "克每升",
}
_MemoryKind = Literal["term", "rule", "verification"]
_Alias = Annotated[str, Field(min_length=2, max_length=80)]


def _parse_cn_int(token):
    if not token:
        return None
    if all(ch in _CN_DIGITS for ch in token):
        if len(token) == 1:
            return _CN_DIGITS[token]
        return int("".join(str(_CN_DIGITS[ch]) for ch in token))
    total = 0
    section = 0
    number = 0
    has_digit = False
    for ch in token:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            has_digit = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if not has_digit and unit == 10:
                number = 1
            section += number * unit
            number = 0
            has_digit = False
        elif ch == "万":
            section = (section + number) * 10000
            total += section
            section = 0
            number = 0
            has_digit = False
        else:
            return None
    return total + section + number


def _parse_cn_numeral(token):
    if "点" in token:
        whole, frac = token.split("点", 1)
        if not frac or not all(ch in _CN_DIGITS for ch in frac):
            return []
        int_val = _parse_cn_int(whole) if whole else 0
        if int_val is None:
            return []
        return [f"{int_val}.{''.join(str(_CN_DIGITS[ch]) for ch in frac)}"]
    value = _parse_cn_int(token)
    if value is None:
        return []
    out = [str(value)]
    if token.endswith("万") and len(token) > 1:
        prefix = _parse_cn_int(token[:-1])
        if prefix is not None:
            out.append(str(prefix))
    return out


def _extract_figures(text):
    norm = folded(text)
    figures = set(re.findall(r"\d+(?:\.\d+)?", norm))
    for match in _CN_NUMERAL.findall(norm):
        figures.update(_parse_cn_numeral(match))
    return figures


def _normalized_comparisons(text):
    pairs = set()
    for op, num in _COMPARISON_EXPR.findall(_claim_text(text)):
        norm_op = _RELATION_EQUIV.get(op, op)
        if re.fullmatch(r"\d+(?:\.\d+)?", num):
            pairs.add((norm_op, num))
        else:
            for parsed in _parse_cn_numeral(num):
                pairs.add((norm_op, parsed))
    return pairs


def _clean(value):
    return re.sub(r"\s+", " ", value).strip()


def _canonical(value):
    return "".join(char for char in folded(value) if char.isalnum())


def _claim_text(value):
    return _clean(folded(value))


_CN_PCT_BODY = r"(?:[零〇一二两三四五六七八九十千万]|百(?!分之))+"
_PERCENT_TOKEN = re.compile(
    rf"百分之\s*(?:(\d+(?:\.\d+)?)|({_CN_PCT_BODY}(?:点[零〇一二三四五六七八九]+)?))|(\d+(?:\.\d+)?)\s*[%％]"
)


def extract_percentage_tokens(value):
    """Return ordered list of (raw_token, normalized_float) for % / 百分之 expressions."""
    norm = unicodedata.normalize("NFKC", value or "")
    out = []
    seen = set()
    for match in _PERCENT_TOKEN.finditer(norm):
        raw = match.group(0).strip()
        num = match.group(1) or match.group(2) or match.group(3)
        if not num:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", num):
            vals = [float(num)]
        else:
            vals = [float(p) for p in _parse_cn_numeral(num)]
        for val in vals:
            rounded = round(val, 4)
            key = (raw, rounded)
            if key not in seen:
                seen.add(key)
                out.append((raw, rounded))
    return out


def extract_percentages(value):
    """Return normalized numeric percentage values (e.g., 80.0 for '80%' / '百分之八十')."""
    return {val for _, val in extract_percentage_tokens(value)}


def _measured_quantities(value):
    items = set()
    norm = unicodedata.normalize("NFKC", value)
    for relation, number, unit in _MEASURED_QUANTITY.findall(norm):
        norm_rel = _RELATION_EQUIV.get(relation, relation)
        norm_unit = _CONCENTRATION_UNIT_SPELLINGS.get(unit, unit)
        if re.fullmatch(r"-?\d+(?:\.\d+)?", number):
            items.add((norm_rel, number, norm_unit))
        else:
            for parsed in _parse_cn_numeral(number):
                items.add((norm_rel, parsed, norm_unit))
    for relation, number in re.findall(
        r"(大于等于|小于等于|不低于|不高于|不少于|不超过|低于|高于|超过|小于|大于|等于|至少|至多|[<>≤≥=]{1,2})?"
        rf"\s*百分之\s*(\d+(?:\.\d+)?|{_CN_PCT_BODY}(?:点[零〇一二三四五六七八九]+)?)",
        norm,
    ):
        norm_rel = _RELATION_EQUIV.get(relation, relation)
        if re.fullmatch(r"\d+(?:\.\d+)?", number):
            items.add((norm_rel, number, "%"))
        else:
            for parsed in _parse_cn_numeral(number):
                items.add((norm_rel, parsed, "%"))
    return items


def _model_counts(text):
    return {(match["model"] or match["following_model"], match["count"] or match["preceding_count"],
             match["unit"] or match["preceding_unit"]) for match in _MODEL_COUNT.finditer(text)}


def _concentration_spellings(value):
    return _MEASURED_QUANTITY.sub(
        lambda match: match[0].removesuffix(match[3]) + _CONCENTRATION_UNIT_SPELLINGS.get(match[3], match[3]),
        unicodedata.normalize("NFKC", value))


def _token(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _pairs(value, size=2):
    return {value[i:i + size] for i in range(len(value) - size + 1)}


def _recent_pairs(value, limit=800, size=2):
    seen = set()
    out = []
    for i in range(len(value) - size, -1, -1):
        pair = value[i:i + size]
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
            if len(out) >= limit:
                break
    return out


def _today(stamp=None):
    return datetime.fromtimestamp(stamp).date().isoformat() if stamp else date.today().isoformat()


def _entry_key(project, entry_id):
    return project + ":" + entry_id


def _entry_words(entry):
    return [entry["subject"], entry["key"], *entry["aliases"]]


def _index_prefixes(entry):
    return {_canonical(word)[:2] for word in _entry_words(entry) if len(_canonical(word)) >= 2}


def _has(word, text):
    return bool(word and (_mentions_fast(folded(text), word) or
                          not word.isascii() and not re.search(r"[<>≤≥=+%\d]", word)
                          and len(_canonical(word)) >= 3 and _canonical(word) in _canonical(text)))


def _same_equipment_count_claim(left, right):
    first, second = (_TYPED_EQUIPMENT_COUNT.findall(folded(text)) for text in (left, right))
    if len(first) != 1 or len(second) != 1 or first[0][0] == second[0][0] or first[0][1:] != second[0][1:]:
        return False
    def without_count_or_cue(text):
        return _canonical(_COUNT_CHANGE_CUE.sub("", _TYPED_EQUIPMENT_COUNT.sub(
            lambda match: match[2] + match[3], folded(text))))
    return without_count_or_cue(left) == without_count_or_cue(right)


def _date_stated(effective_on, meeting_date, quotes):
    effective = date.fromisoformat(effective_on)
    meeting = date.fromisoformat(meeting_date)
    if effective == meeting:
        return True
    words = folded(quotes)
    for year, month, day in re.findall(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日起号]",
                                       words):
        if (int(year or meeting.year), int(month), int(day)) == (effective.year, effective.month, effective.day):
            return True
    if effective_on in words:
        return True
    if "下月" in words and effective.day == 1:
        return (effective.year * 12 + effective.month) - (meeting.year * 12 + meeting.month) == 1
    return False


class MemoryItem(Contract):
    kind: _MemoryKind
    subject: str = Field(min_length=2, max_length=80)
    key: str = Field(min_length=2, max_length=80)
    text: str = Field(min_length=4, max_length=400)
    aliases: list[_Alias] = Field(default_factory=list, max_length=6)
    effective_on: str | None = None
    scope: str = Field(default="", max_length=120)

    @field_validator("subject", "key", "text")
    @classmethod
    def meaningful(cls, value):
        value = _clean(value)
        if len(_canonical(value)) < 2 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("记忆内容缺少可用文字")
        return value

    @field_validator("aliases")
    @classmethod
    def meaningful_aliases(cls, aliases):
        return list(dict.fromkeys(_clean(v) for v in aliases if len(_canonical(v)) >= 2))

    @field_validator("effective_on")
    @classmethod
    def date_only(cls, value):
        if value is None:
            return value
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("日期格式应为 YYYY-MM-DD")
        return value

    @field_validator("scope")
    @classmethod
    def clean_scope(cls, value):
        return _clean(value)


class MemoryEdit(MemoryItem):
    pinned: bool = False


def learning_spans(text):
    """Partition the original text, keeping adjacent sentences together when they fit."""
    limit = LEARNING_QUOTE_LIMIT
    if len(text) <= limit:
        yield 0, len(text)
        return
    boundaries = [end for _, end in utterance_spans(text, limit)]
    boundaries.append(len(text))
    start = previous = 0
    for end in boundaries:
        if end - start > limit and previous > start:
            yield start, previous
            start = previous
        while end - start > limit:
            yield start, start + limit
            start += limit
        previous = end
    if start < len(text):
        yield start, len(text)


class LearningQuote(Contract):
    id: int = Field(ge=1)
    quote: str = Field(min_length=4, max_length=LEARNING_QUOTE_LIMIT)
    offset: int | None = Field(default=None, ge=0)

    @staticmethod
    def is_eligible(text):
        return 4 <= len(text) <= LEARNING_QUOTE_LIMIT and len(_canonical(text)) >= 4


class LearningCandidate(MemoryItem):
    confidence: Literal["explicit", "inferred"]
    change: Literal["new", "replace", "exception"]


class LearnedMemory(LearningCandidate):
    sources: list[LearningQuote] = Field(min_length=1, max_length=DIRECT_MAX_EVIDENCE)


class LearningDraft(LearningCandidate):
    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=DIRECT_MAX_EVIDENCE)


class LearningNomination(Contract):
    """A low-friction candidate; the reviewer supplies the final normalized fields."""

    kind: _MemoryKind
    text: str = Field(min_length=4, max_length=240)
    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=4)
    subject: str = Field(default="", max_length=80)
    key: str = Field(default="", max_length=80)
    aliases: list[_Alias] = Field(default_factory=list, max_length=6)
    effective_on: str | None = None
    scope: str = Field(default="", max_length=120)
    confidence: Literal["explicit", "inferred"] = "inferred"
    change: Literal["new", "replace", "exception"] = "new"


class LearnedNomination(LearningNomination):
    sources: list[LearningQuote] = Field(min_length=1, max_length=4)


class LearningEnvelope(Contract):
    entries: list[Any] = Field(max_length=MAX_LEARNING_ENTRIES)


class LearningResult(LearningEnvelope):
    entries: list[LearningNomination] = Field(max_length=MAX_LEARNING_ENTRIES)


class BusinessMemory:
    def __init__(self, workbench):
        self.wb = workbench
        self.store = workbench.store
        self._view_cache_lock = threading.Lock()
        self._view_cache = {}
        self._seg_stats_cache_lock = threading.Lock()
        self._seg_stats_cache = None
        self._hotwords_cache_lock = threading.Lock()
        self._hotwords_cache = {}
        self._ordered_cache_lock = threading.Lock()
        self._ordered_cache = None
        self._meta_rows_cache = None
        self._lookup_target_cache_lock = threading.Lock()
        self._lookup_target_cache = {}
        self._aspect_norm_cache = {}
        self._phonetic_cache = {}
        bm_ref = weakref.ref(self)

        def _clear_ordered_cache(external=False):
            if external:
                inst = bm_ref()
                if inst is not None:
                    with inst._ordered_cache_lock:
                        inst._ordered_cache = None
                        inst._meta_rows_cache = None
                    with inst._lookup_target_cache_lock:
                        inst._lookup_target_cache.clear()

        self.store.add_invalidation_listener(_clear_ordered_cache)
        with self.store.transaction() as db:
            existing_indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            expected_indexes = {
                "idx_bm_terms_entry",
                "idx_bm_entry_family",
                "idx_bm_entry_unprefixed_proj",
                "idx_bm_entry_active_updated",
                "idx_bm_seg_ref_entry",
                "idx_bm_seg_ref_mid",
                "idx_bm_v31_fact_issue",
                "idx_bm_v31_fact_meeting",
                "idx_bm_v31_lookup_key",
                "idx_bm_v31_fact_job_status",
            }
            db.execute("""CREATE TABLE IF NOT EXISTS wb_business_memory_terms (
                project TEXT NOT NULL, prefix TEXT NOT NULL, entry_id TEXT NOT NULL,
                PRIMARY KEY (project,prefix,entry_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_bm_terms_entry ON wb_business_memory_terms(project, entry_id)")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_entry_family
                ON records(json_extract(data,'$.family_digest'), json_extract(data,'$.scope_digest'))
                WHERE kind='wb_business_memory_entry'""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_entry_unprefixed_proj
                ON records(json_extract(data,'$.project_id'))
                WHERE kind='wb_business_memory_entry' AND instr(id, ':')=0""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_entry_active_updated
                ON records(substr(id, 1, instr(id, ':') - 1), json_extract(data,'$.updated_at') DESC, id)
                WHERE kind='wb_business_memory_entry' AND json_extract(data,'$.status')='active'""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_v31_fact_issue
                ON records(substr(id, 1, instr(id, ':') - 1), json_extract(data,'$.issue_id'), json_extract(data,'$.aspect_key'))
                WHERE kind='wb_memory_fact'""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_v31_fact_meeting
                ON records(json_extract(data,'$.meeting_id'))
                WHERE kind='wb_memory_fact'""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_v31_lookup_key
                ON records(substr(id, 1, instr(id, ':') - 1), json_extract(data,'$.norm_key'))
                WHERE kind='wb_memory_lookup'""")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_bm_v31_fact_job_status
                ON records(substr(id, 1, instr(id, ':') - 1), json_extract(data,'$.status'))
                WHERE kind='wb_memory_fact_job'""")
            db.execute("""CREATE TABLE IF NOT EXISTS wb_business_memory_seg_ref (
                project TEXT NOT NULL,
                meeting_id TEXT NOT NULL,
                segment_id TEXT NOT NULL,
                entry_id TEXT NOT NULL,
                PRIMARY KEY (project, meeting_id, segment_id, entry_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_bm_seg_ref_entry ON wb_business_memory_seg_ref(project, entry_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_bm_seg_ref_mid ON wb_business_memory_seg_ref(meeting_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_bm_seg_ref_eid ON wb_business_memory_seg_ref(entry_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS wb_business_memory_seg_ref_dirty (
                record_id TEXT PRIMARY KEY)""")
            db.execute("""CREATE TABLE IF NOT EXISTS wb_business_memory_epoch (
                id INTEGER PRIMARY KEY CHECK(id=1),
                token TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO wb_business_memory_epoch(id, token) VALUES (1, lower(hex(randomblob(8))))")
            db.execute("""CREATE TABLE IF NOT EXISTS wb_bm_seg_epoch (
                id INTEGER PRIMARY KEY CHECK(id=1),
                token TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO wb_bm_seg_epoch(id, token) VALUES (1, lower(hex(randomblob(8))))")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_epoch_ins
                AFTER INSERT ON wb_segment_meta
                WHEN NEW.type='transcript.final' AND NEW.transcript_disputed=0
                BEGIN
                  UPDATE wb_bm_seg_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_epoch_upd
                AFTER UPDATE ON wb_segment_meta
                WHEN (OLD.type='transcript.final' AND OLD.transcript_disputed=0)
                  OR (NEW.type='transcript.final' AND NEW.transcript_disputed=0)
                BEGIN
                  UPDATE wb_bm_seg_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_epoch_del
                AFTER DELETE ON wb_segment_meta
                WHEN OLD.type='transcript.final' AND OLD.transcript_disputed=0
                BEGIN
                  UPDATE wb_bm_seg_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")

            # Older binaries know only the raw source/settings rows. These two
            # additive triggers preserve deletion and revocation while downgraded.
            db.execute("""CREATE TRIGGER IF NOT EXISTS wb_finished_memory_delete_source
                AFTER DELETE ON records WHEN OLD.kind='wb_business_memory_source' BEGIN
                  DELETE FROM records WHERE kind IN ('wb_memory_artifact_source','wb_memory_artifact_revoked')
                    AND id >= OLD.id || ':' AND id < OLD.id || ';';
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS wb_finished_memory_old_client_revocation
                AFTER UPDATE OF data ON records WHEN OLD.kind='wb_business_memory_settings'
                  AND json_extract(NEW.data,'$.artifact_contract')=1
                  AND json_extract(OLD.data,'$.artifact_grant')=json_extract(NEW.data,'$.artifact_grant')
                  AND (json_extract(NEW.data,'$.enabled') IS NOT 1
                       OR json_extract(NEW.data,'$.recipient_id') IS NOT json_extract(OLD.data,'$.recipient_id'))
                BEGIN
                  UPDATE records SET data=json_set(data,'$.artifact_contract',0,'$.artifact_grant',NULL)
                    WHERE kind=NEW.kind AND id=NEW.id;
                END""")
            # Pure built-in SQL triggers using ON CONFLICT DO NOTHING (safe under
            # outer ON CONFLICT DO UPDATE statements) keep seg_ref dirty tracking
            # and hotwords cache invalidation exact across N -> N-1 -> N or direct writes.
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_ref_dirty_ins
                AFTER INSERT ON records WHEN NEW.kind='wb_business_memory_entry' BEGIN
                  INSERT INTO wb_business_memory_seg_ref_dirty(record_id) VALUES (NEW.id)
                    ON CONFLICT(record_id) DO NOTHING;
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_ref_dirty_upd
                AFTER UPDATE ON records WHEN NEW.kind='wb_business_memory_entry' BEGIN
                  INSERT INTO wb_business_memory_seg_ref_dirty(record_id) VALUES (NEW.id)
                    ON CONFLICT(record_id) DO NOTHING;
                  INSERT INTO wb_business_memory_seg_ref_dirty(record_id) VALUES (OLD.id)
                    ON CONFLICT(record_id) DO NOTHING;
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_seg_ref_dirty_del
                AFTER DELETE ON records WHEN OLD.kind='wb_business_memory_entry' BEGIN
                  INSERT INTO wb_business_memory_seg_ref_dirty(record_id) VALUES (OLD.id)
                    ON CONFLICT(record_id) DO NOTHING;
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meta_ins
                AFTER INSERT ON records WHEN NEW.kind IN (
                    'wb_business_memory_settings','wb_business_memory_source',
                    'wb_memory_preferences','wb_memory_artifact_source','wb_memory_artifact_revoked'
                ) BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meta_upd
                AFTER UPDATE ON records WHEN NEW.kind IN (
                    'wb_business_memory_settings','wb_business_memory_source',
                    'wb_memory_preferences','wb_memory_artifact_source','wb_memory_artifact_revoked'
                ) BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meta_del
                AFTER DELETE ON records WHEN OLD.kind IN (
                    'wb_business_memory_settings','wb_business_memory_source',
                    'wb_memory_preferences','wb_memory_artifact_source','wb_memory_artifact_revoked'
                ) BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meeting_ins
                AFTER INSERT ON records WHEN NEW.kind='wb_meeting'
                  AND json_extract(NEW.data,'$.state')='ended' BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meeting_upd
                AFTER UPDATE ON records WHEN NEW.kind='wb_meeting'
                  AND (json_extract(OLD.data,'$.state')='ended' OR json_extract(NEW.data,'$.state')='ended') BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_meeting_del
                AFTER DELETE ON records WHEN OLD.kind='wb_meeting'
                  AND json_extract(OLD.data,'$.state')='ended' BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_seg_ins
                AFTER INSERT ON records WHEN NEW.kind='wb_segment' BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8)))
                  WHERE id=1 AND EXISTS (
                    SELECT 1 FROM wb_business_memory_seg_ref
                    WHERE meeting_id=coalesce(
                      json_extract(NEW.data,'$.meeting_id'),
                      CASE WHEN instr(NEW.id,':')>1 THEN substr(NEW.id,1,instr(NEW.id,':')-1) END
                    )
                  );
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_seg_upd
                AFTER UPDATE ON records WHEN NEW.kind='wb_segment' BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8)))
                  WHERE id=1 AND EXISTS (
                    SELECT 1 FROM wb_business_memory_seg_ref
                    WHERE meeting_id=coalesce(
                      json_extract(NEW.data,'$.meeting_id'),
                      CASE WHEN instr(NEW.id,':')>1 THEN substr(NEW.id,1,instr(NEW.id,':')-1) END
                    )
                  );
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_seg_del
                AFTER DELETE ON records WHEN OLD.kind='wb_segment' BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8)))
                  WHERE id=1 AND EXISTS (
                    SELECT 1 FROM wb_business_memory_seg_ref
                    WHERE meeting_id=coalesce(
                      json_extract(OLD.data,'$.meeting_id'),
                      CASE WHEN instr(OLD.id,':')>1 THEN substr(OLD.id,1,instr(OLD.id,':')-1) END
                    )
                  );
                END""")
            # V2 additive epoch triggers (1 per DML event to keep SQLite trigger overhead O(1))
            # close remaining cache invalidation blind spots: summary revisions, jobs, forgotten
            # tombstones, non-ended meeting metadata, and segment mutations while any dirty entry
            # may reference segments (deleted or has groups/meeting_id).
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_v2_ins
                AFTER INSERT ON records WHEN
                    NEW.kind IN (
                        'wb_summary_memory_revision','wb_summary_revision','wb_summary_revision_export',
                        'wb_business_memory_job','wb_business_memory_forgotten'
                    )
                    OR (NEW.kind='wb_meeting' AND coalesce(json_extract(NEW.data,'$.state'),'')<>'ended')
                    OR (NEW.kind='wb_segment' AND EXISTS (
                        SELECT 1 FROM wb_business_memory_seg_ref_dirty d
                        LEFT JOIN records r ON r.kind='wb_business_memory_entry' AND r.id=d.record_id
                        WHERE r.id IS NULL
                           OR coalesce(json_array_length(r.data,'$.groups'),0)>0
                           OR json_extract(r.data,'$.meeting_id') IS NOT NULL
                        LIMIT 1
                    ))
                BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_v2_upd
                AFTER UPDATE ON records WHEN
                    OLD.kind IN (
                        'wb_summary_memory_revision','wb_summary_revision','wb_summary_revision_export',
                        'wb_business_memory_job','wb_business_memory_forgotten'
                    )
                    OR NEW.kind IN (
                        'wb_summary_memory_revision','wb_summary_revision','wb_summary_revision_export',
                        'wb_business_memory_job','wb_business_memory_forgotten'
                    )
                    OR (NEW.kind='wb_meeting'
                        AND coalesce(json_extract(OLD.data,'$.state'),'')<>'ended'
                        AND coalesce(json_extract(NEW.data,'$.state'),'')<>'ended'
                        AND (
                            json_extract(OLD.data,'$.state') IS NOT json_extract(NEW.data,'$.state')
                            OR json_extract(OLD.data,'$.title') IS NOT json_extract(NEW.data,'$.title')
                            OR json_extract(OLD.data,'$.mode') IS NOT json_extract(NEW.data,'$.mode')
                            OR json_extract(OLD.data,'$.transcript_revision_epoch') IS NOT json_extract(NEW.data,'$.transcript_revision_epoch')
                            OR json_extract(OLD.data,'$.permissions') IS NOT json_extract(NEW.data,'$.permissions')
                            OR json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
                        ))
                    OR (NEW.kind='wb_segment' AND EXISTS (
                        SELECT 1 FROM wb_business_memory_seg_ref_dirty d
                        LEFT JOIN records r ON r.kind='wb_business_memory_entry' AND r.id=d.record_id
                        WHERE r.id IS NULL
                           OR coalesce(json_array_length(r.data,'$.groups'),0)>0
                           OR json_extract(r.data,'$.meeting_id') IS NOT NULL
                        LIMIT 1
                    ))
                BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS trg_bm_epoch_v2_del
                AFTER DELETE ON records WHEN
                    OLD.kind IN (
                        'wb_summary_memory_revision','wb_summary_revision','wb_summary_revision_export',
                        'wb_business_memory_job','wb_business_memory_forgotten'
                    )
                    OR (OLD.kind='wb_meeting' AND coalesce(json_extract(OLD.data,'$.state'),'')<>'ended')
                    OR (OLD.kind='wb_segment' AND EXISTS (
                        SELECT 1 FROM wb_business_memory_seg_ref_dirty d
                        LEFT JOIN records r ON r.kind='wb_business_memory_entry' AND r.id=d.record_id
                        WHERE r.id IS NULL
                           OR coalesce(json_array_length(r.data,'$.groups'),0)>0
                           OR json_extract(r.data,'$.meeting_id') IS NOT NULL
                        LIMIT 1
                    ))
                BEGIN
                  UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1;
                END""")
            # V3.1 downgrade-safe cleanup trigger: zero extra INSERT/UPDATE triggers on
            # `records` (preserving strict O(1) SQL trace bounds on hot write paths), while
            # ensuring physical meeting/source deletion cleans per-meeting v11 rows and
            # ONLY true orphan non-forgotten issues (or forgotten tombstones once the
            # entire workspace has zero surviving meetings).
            self._ensure_v31_cascade_delete_trigger(db)
            self._fence_legacy_auto_sources(db)
            self._migrate_artifact_sources(db)
            self._migrate_seg_refs(db)
            self._sync_v31_seg_refs_on_init(db)
            self._reconcile_v31_restrictions_on_init(db)
            if not expected_indexes <= existing_indexes:
                self.store._analyze_if_populated(db)

    _V31_CASCADE_DELETE_TRIGGER_SQL = """CREATE TRIGGER wb_v31_cascade_delete
                AFTER DELETE ON records WHEN OLD.kind IN ('wb_meeting', 'wb_business_memory_source') BEGIN
                  DELETE FROM records WHERE kind IN ('wb_memory_fact', 'wb_memory_lookup', 'wb_memory_fact_job')
                    AND json_extract(data,'$.meeting_id')=CASE
                        WHEN OLD.kind='wb_meeting' THEN OLD.id
                        ELSE substr(OLD.id, instr(OLD.id, ':') + 1)
                    END;
                  DELETE FROM records WHERE kind='wb_memory_issue'
                    AND json_extract(data,'$.project_id')=CASE
                        WHEN OLD.kind='wb_meeting' THEN json_extract(OLD.data,'$.project_id')
                        ELSE substr(OLD.id, 1, instr(OLD.id, ':') - 1)
                    END
                    AND (
                        (coalesce(json_extract(data,'$.forgotten'), 0)=0
                         AND NOT EXISTS (
                             SELECT 1 FROM records AS rf
                             WHERE rf.kind='wb_memory_fact'
                               AND substr(rf.id, 1, instr(rf.id, ':') - 1)=json_extract(records.data,'$.project_id')
                               AND json_extract(rf.data,'$.issue_id')=json_extract(records.data,'$.issue_id')
                               AND coalesce(json_extract(rf.data,'$.status'), 'active')!='forgotten'
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM records AS rf2
                             WHERE rf2.kind='wb_memory_fact'
                               AND instr(rf2.id, ':')=0
                               AND json_extract(rf2.data,'$.project_id')=json_extract(records.data,'$.project_id')
                               AND json_extract(rf2.data,'$.issue_id')=json_extract(records.data,'$.issue_id')
                               AND coalesce(json_extract(rf2.data,'$.status'), 'active')!='forgotten'
                         ))
                        OR
                        (coalesce(json_extract(data,'$.forgotten'), 0)=1
                         AND NOT EXISTS (
                             SELECT 1 FROM records AS rm
                             WHERE rm.kind='wb_meeting'
                               AND json_extract(rm.data,'$.project_id')=json_extract(records.data,'$.project_id')
                               AND coalesce(json_extract(rm.data,'$.state'), '')!='deleted'
                         ))
                    );
                END"""

    @classmethod
    def _ensure_v31_cascade_delete_trigger(cls, db):
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='wb_v31_cascade_delete'",
        ).fetchone()
        if not row or row[0] != cls._V31_CASCADE_DELETE_TRIGGER_SQL:
            db.execute("DROP TRIGGER IF EXISTS wb_v31_cascade_delete")
            db.execute(cls._V31_CASCADE_DELETE_TRIGGER_SQL)

    _V10_REQUIRED_ENTRY_KEYS = (
        "id", "version", "kind", "subject", "key", "scope", "text", "aliases",
        "effective_on", "meeting_id", "created_at", "updated_at", "pinned",
        "origin", "status", "groups",
    )

    @classmethod
    def _is_well_formed_v10_entry(cls, entry):
        return (
            isinstance(entry, dict)
            and all(k in entry for k in cls._V10_REQUIRED_ENTRY_KEYS)
            and entry.get("kind") in {"term", "rule", "verification"}
            and isinstance(entry.get("version"), int)
            and isinstance(entry.get("aliases"), list)
            and isinstance(entry.get("groups"), list)
        )

    @staticmethod
    def _entry_seg_refs(entry):
        refs = set()
        if not isinstance(entry, dict):
            return refs
        entry_mid = entry.get("meeting_id")
        if entry_mid:
            refs.add((entry_mid, _MEETING_REF_SENTINEL))
        groups = entry.get("groups")
        if not isinstance(groups, list):
            return refs
        for group in groups:
            if not isinstance(group, dict):
                continue
            gmid = group.get("meeting_id")
            if not gmid:
                continue
            refs.add((gmid, _MEETING_REF_SENTINEL))
            for q in (group.get("quotes") if isinstance(group.get("quotes"), list) else ()):
                if isinstance(q, dict) and q.get("segment_id") is not None:
                    refs.add((gmid, q["segment_id"]))
            for claim in (group.get("claim_evidence") if isinstance(group.get("claim_evidence"), list) else ()):
                if not isinstance(claim, dict):
                    continue
                for q in (claim.get("quotes") if isinstance(claim.get("quotes"), list) else ()):
                    if isinstance(q, dict) and q.get("segment_id") is not None:
                        refs.add((gmid, q["segment_id"]))
                for q in (claim.get("contrary_quotes") if isinstance(claim.get("contrary_quotes"), list) else ()):
                    if isinstance(q, dict) and q.get("segment_id") is not None:
                        refs.add((gmid, q["segment_id"]))
            deps = group.get("dependencies")
            if isinstance(deps, dict):
                for sid in deps:
                    if sid is not None:
                        refs.add((gmid, sid))
        return refs

    def _sync_seg_ref(self, db, project, entry_id, entry, *, record_id=None):
        db.execute("DELETE FROM wb_business_memory_seg_ref WHERE project=? AND entry_id=?", (project, entry_id))
        if entry is not None:
            refs = self._entry_seg_refs(entry)
            if refs:
                db.executemany(
                    "INSERT OR IGNORE INTO wb_business_memory_seg_ref VALUES (?,?,?,?)",
                    [(project, mid, sid, entry_id) for mid, sid in refs],
                )
        dirty_key = _entry_key(project, entry_id) if record_id is None else record_id
        db.execute("DELETE FROM wb_business_memory_seg_ref_dirty WHERE record_id=?", (dirty_key,))

    def _sync_dirty_seg_refs(self, db):
        dirty = db.execute("SELECT record_id FROM wb_business_memory_seg_ref_dirty").fetchall()
        if not dirty:
            return
        for (record_id,) in dirty:
            entry = self._read(db, _ENTRY, record_id)
            if ":" in record_id:
                project, entry_id = record_id.split(":", 1)
                self._sync_seg_ref(db, project, entry_id, entry, record_id=record_id)
            elif entry is not None:
                project = entry.get("project_id") or ""
                entry_id = entry.get("id") or record_id
                if project:
                    self._sync_seg_ref(db, project, entry_id, entry, record_id=record_id)
                else:
                    db.execute("DELETE FROM wb_business_memory_seg_ref_dirty WHERE record_id=?", (record_id,))
            else:
                db.execute("DELETE FROM wb_business_memory_seg_ref WHERE entry_id=?", (record_id,))
                db.execute("DELETE FROM wb_business_memory_seg_ref_dirty WHERE record_id=?", (record_id,))

    @staticmethod
    def _needs_seg_ref_rebuild(db):
        if db.execute("SELECT 1 FROM wb_business_memory_seg_ref LIMIT 1").fetchone() is not None:
            return False
        return db.execute(
            """SELECT 1 FROM records
               WHERE kind='wb_business_memory_entry'
                 AND coalesce(json_extract(data,'$.status'), 'active')='active'
                 AND (
                     json_array_length(data,'$.groups') > 0
                     OR json_extract(data,'$.meeting_id') IS NOT NULL
                 )
               LIMIT 1"""
        ).fetchone() is not None

    def _rebuild_seg_refs(self, db):
        db.execute("DELETE FROM wb_business_memory_seg_ref")
        batch = []
        for row_id, raw in db.execute("SELECT id, data FROM records WHERE kind='wb_business_memory_entry'"):
            entry = json.loads(raw)
            if ":" in row_id:
                project, entry_id = row_id.split(":", 1)
            else:
                project = entry.get("project_id") or ""
                entry_id = entry.get("id") or row_id
                if not project:
                    continue
            for mid, sid in self._entry_seg_refs(entry):
                batch.append((project, mid, sid, entry_id))
            if len(batch) >= 2000:
                db.executemany("INSERT OR IGNORE INTO wb_business_memory_seg_ref VALUES (?,?,?,?)", batch)
                batch.clear()
        if batch:
            db.executemany("INSERT OR IGNORE INTO wb_business_memory_seg_ref VALUES (?,?,?,?)", batch)
        db.execute("DELETE FROM wb_business_memory_seg_ref_dirty")

    def _migrate_seg_refs(self, db):
        marker = "business_memory_seg_ref_v1"
        if self._read(db, "wb_schema", marker):
            self._sync_dirty_seg_refs(db)
            if self._needs_seg_ref_rebuild(db):
                self._rebuild_seg_refs(db)
            return
        self._rebuild_seg_refs(db)
        self.store._put(db, "wb_schema", marker, {"complete": True})

    def _seg_ref_entry_ids(self, db, project, meeting_id, segment_ids=None):
        self._sync_dirty_seg_refs(db)
        if segment_ids is None:
            found = [r[0] for r in db.execute(
                "SELECT DISTINCT entry_id FROM wb_business_memory_seg_ref WHERE project=? AND meeting_id=?",
                (project, meeting_id),
            ).fetchall()]
            if not found and self._needs_seg_ref_rebuild(db):
                self._rebuild_seg_refs(db)
                found = [r[0] for r in db.execute(
                    "SELECT DISTINCT entry_id FROM wb_business_memory_seg_ref WHERE project=? AND meeting_id=?",
                    (project, meeting_id),
                ).fetchall()]
            return found
        sids = list(dict.fromkeys(segment_ids))
        if not sids:
            return []

        def _query():
            res, seen = [], set()
            for offset in range(0, len(sids), 400):
                chunk = sids[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for (eid,) in db.execute(
                    f"SELECT DISTINCT entry_id FROM wb_business_memory_seg_ref WHERE project=? AND meeting_id=? AND segment_id IN ({placeholders})",
                    [project, meeting_id, *chunk],
                ).fetchall():
                    if eid not in seen:
                        seen.add(eid)
                        res.append(eid)
            return res

        found = _query()
        if not found and self._needs_seg_ref_rebuild(db):
            self._rebuild_seg_refs(db)
            found = _query()
        return found

    def _seg_ref_entry_ids_read_safe(self, db, project, meeting_id, segment_ids=None):
        """Query wb_business_memory_seg_ref safely in both write and read-only transactions.

        Return None to fall back to authoritative entries when an old or
        read-only database cannot provide complete segment references.
        """
        available = db.execute(
            """SELECT count(*) FROM sqlite_master
               WHERE (type='table' AND name IN ('wb_business_memory_seg_ref','wb_business_memory_seg_ref_dirty'))
                  OR (type='trigger' AND tbl_name='records' AND name IN (
                      'trg_bm_seg_ref_dirty_ins','trg_bm_seg_ref_dirty_upd','trg_bm_seg_ref_dirty_del'))"""
        ).fetchone()[0]
        if available != 5:
            return None
        extra_dirty = []
        dirty = db.execute("SELECT record_id FROM wb_business_memory_seg_ref_dirty").fetchall()

        def _is_readonly():
            try:
                return bool(db.execute("PRAGMA query_only").fetchone()[0])
            except sqlite3.Error:
                return False

        def _can_retry_ro(exc):
            msg = str(exc).lower()
            return "readonly" in msg or "not authorized" in msg

        if dirty:
            synced = False
            if not _is_readonly():
                try:
                    self._sync_dirty_seg_refs(db)
                    synced = True
                except sqlite3.DatabaseError as exc:
                    if not _can_retry_ro(exc):
                        raise
            if not synced:
                prefix = project + ":"
                for (record_id,) in dirty:
                    if record_id.startswith(prefix):
                        extra_dirty.append(record_id[len(prefix):])
                    elif ":" not in record_id:
                        extra_dirty.append(record_id)

        def _query():
            if segment_ids is None:
                return [r[0] for r in db.execute(
                    "SELECT DISTINCT entry_id FROM wb_business_memory_seg_ref WHERE project=? AND meeting_id=?",
                    (project, meeting_id),
                ).fetchall()]
            sids = list(dict.fromkeys(segment_ids))
            if not sids:
                return []
            res, seen = [], set()
            for offset in range(0, len(sids), 400):
                chunk = sids[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for (eid,) in db.execute(
                    f"SELECT DISTINCT entry_id FROM wb_business_memory_seg_ref "
                    f"WHERE project=? AND meeting_id=? AND segment_id IN ({placeholders})",
                    [project, meeting_id, *chunk],
                ).fetchall():
                    if eid not in seen:
                        seen.add(eid)
                        res.append(eid)
            return res

        found = _query()
        if not found and self._needs_seg_ref_rebuild(db):
            if _is_readonly():
                return None
            try:
                self._rebuild_seg_refs(db)
                found = _query()
            except sqlite3.DatabaseError as exc:
                if _can_retry_ro(exc):
                    return None
                raise
        if extra_dirty:
            seen = set(found)
            for eid in extra_dirty:
                if eid not in seen:
                    seen.add(eid)
                    found.append(eid)
        return found

    @staticmethod
    def _read_active_entries_sorted(db, project, entry_ids, *, quality_view, corrected_only=False):
        """Use the same SQLite ordering and visibility rules for indexed and fallback reads."""
        if entry_ids is None:
            condition = "substr(id, 1, instr(id, ':') - 1)=?"
            scope = project
        else:
            if not entry_ids:
                return []
            condition = "id IN (SELECT value FROM json_each(?))"
            scope = json.dumps([_entry_key(project, eid) for eid in dict.fromkeys(entry_ids)])
        if corrected_only:
            condition += " AND json_extract(data,'$.origin')='corrected'"
        if not quality_view:
            condition += " AND (json_extract(data,'$.origin')!='learned' OR NOT coalesce(json_extract(data,'$.quality_only'),0))"
        return [
            json.loads(row[0])
            for row in db.execute(
                f"""SELECT data FROM records WHERE kind='wb_business_memory_entry'
                      AND json_extract(data,'$.status')='active' AND {condition}
                    ORDER BY json_extract(data,'$.updated_at') DESC, id""",
                (scope,),
            )
        ]

    @staticmethod
    def _fetch_segments_by_ids(db, ids):
        if not ids:
            return []
        raw_by_id = {}
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row_id, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                chunk,
            ):
                raw_by_id[row_id] = raw
        return [json.loads(raw_by_id[rid]) for rid in ids if rid in raw_by_id]

    @staticmethod
    def _has_reordered_segments(db, mid):
        try:
            return db.execute(
                f"""SELECT 1 FROM records INDEXED BY idx_wb_seg_reordered_v2
                    WHERE {WB_SEG_REORDERED_WHERE} AND {WB_SEG_REORDERED_MID_EXPR}=?
                    UNION ALL
                    SELECT 1 FROM records INDEXED BY idx_wb_seg_file_order
                    WHERE {WB_SEG_FILE_ORDER_WHERE} AND id>? AND id<? LIMIT 1""",
                (mid, mid + ":", mid + ";"),
            ).fetchone() is not None
        except sqlite3.OperationalError:
            return True

    def _segment_meta_current(self, db, mid):
        if getattr(db, "writable_blob_opened", False):
            return False
        if not self.store.meta_index_trusted(db, "wb_segment", meeting_id=mid):
            return False
        # Legacy records can disagree with their canonical meeting-key prefix.
        # Compare both ranges without loading full transcript payloads.
        bounds = (mid + ":", mid + ";")
        return bool(db.execute(
            """SELECT (SELECT count(*) FROM records WHERE kind='wb_segment' AND id>? AND id<?)
                    = (SELECT count(*) FROM wb_segment_meta WHERE meeting_id=? AND id>? AND id<?)""",
            (*bounds, mid, *bounds),
        ).fetchone()[0])

    def _can_use_seq_meta_order(self, db, mid, meeting=None):
        if meeting is None:
            meeting = self._read(db, "wb_meeting", mid)
        if meeting is None or meeting.get("input_kind") == "audio_file":
            return False
        return not self._has_reordered_segments(db, mid) and self._segment_meta_current(db, mid)

    def _ordered_cache_key(self, db, mid):
        if getattr(db, "writable_blob_opened", False):
            return None
        scope = f"seg:{mid}"
        seg_seq = self.store.speaker_dep_seq(db, scope)
        if seg_seq is None:
            return None
        # Reject rolled-back sequence reuse, retired handles and snapshots that
        # predate the last external commit, including unversioned legacy edits.
        committed = self.store.committed_dep_seq(scope)
        if committed is None or seg_seq != committed[0]:
            return None
        if self.store.snapshot_external_version(db) != committed[1]:
            return None
        try:
            stat_id = self.store._database_file_id()
        except OSError:
            return None
        if getattr(db, "file_identity", None) != stat_id:
            return None
        return (str(self.store.path), stat_id, mid, seg_seq, committed[1])

    def _ordered_segments(self, db, mid):
        cache_key = self._ordered_cache_key(db, mid)
        if cache_key is not None:
            with self._ordered_cache_lock:
                cached = self._ordered_cache
                if cached is not None and cached[0] == cache_key:
                    return cached[1]
        lower, upper = mid + ":", mid + ";"
        ordered = tuple(sorted(
            (json.loads(row[0]) for row in db.execute(
                """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                AND json_extract(data,'$.type')='transcript.final'
                AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)""", (lower, upper))),
            key=self._discussion_position,
        ))
        if cache_key is not None and self._ordered_cache_key(db, mid) == cache_key:
            with self._ordered_cache_lock:
                self._ordered_cache = (cache_key, ordered)
        return ordered

    def _ordered_meta_rows(self, db, mid):
        cache_key = self._ordered_cache_key(db, mid)
        epoch = self._seg_stats_epoch(db)
        cache_key = (*cache_key, epoch) if cache_key is not None and epoch is not None else None
        if cache_key is not None:
            with self._ordered_cache_lock:
                cached = self._meta_rows_cache
                if cached is not None and cached[0] == cache_key:
                    return cached[1]
        lower, upper = mid + ":", mid + ";"
        meta_rows = tuple(
            db.execute(
                """SELECT id, event_seq, text_len FROM wb_segment_meta
                   WHERE meeting_id=? AND id>? AND id<?
                     AND type='transcript.final' AND transcript_disputed=0
                   ORDER BY event_seq ASC, id ASC""",
                (mid, lower, upper),
            ).fetchall()
        )
        if (cache_key is not None and self._ordered_cache_key(db, mid) == cache_key[:-1]
                and self._seg_stats_epoch(db) == epoch):
            with self._ordered_cache_lock:
                self._meta_rows_cache = (cache_key, meta_rows)
        return meta_rows

    @staticmethod
    def _read_entries(db, project, entry_ids):
        if not entry_ids:
            return []
        unique_ids = list(dict.fromkeys(entry_ids))
        keys = [_entry_key(project, eid) for eid in unique_ids]
        by_eid = {}
        for offset in range(0, len(keys), 400):
            chunk = keys[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row_id, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_business_memory_entry' AND id IN ({placeholders})",
                chunk,
            ):
                by_eid[row_id.split(":", 1)[1]] = json.loads(raw)
        missing = [eid for eid in unique_ids if eid not in by_eid]
        if missing:
            for offset in range(0, len(missing), 400):
                chunk = missing[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                for row_id, raw in db.execute(
                    f"SELECT id, data FROM records WHERE kind='wb_business_memory_entry' "
                    f"AND id IN ({placeholders}) AND json_extract(data,'$.project_id')=?",
                    [*chunk, project],
                ):
                    by_eid[row_id] = json.loads(raw)
        return [by_eid[eid] for eid in unique_ids if eid in by_eid]

    @staticmethod
    def _family_entries(db, project, family_digest, scope_digest):
        prefix = project + ":"
        if family_digest is None or scope_digest is None:
            rows = db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_business_memory_entry'
                     AND json_extract(data,'$.family_digest') IS ?
                     AND json_extract(data,'$.scope_digest') IS ?""",
                (family_digest, scope_digest),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_business_memory_entry'
                     AND json_extract(data,'$.family_digest')=?
                     AND json_extract(data,'$.scope_digest')=?""",
                (family_digest, scope_digest),
            ).fetchall()
        return [json.loads(raw) for row_id, raw in rows if row_id.startswith(prefix)]

    @staticmethod
    def _new_memo():
        return {
            "meetings": {},
            "sources": {},
            "snapshots": {},
            "segments": {},
            "artifact_sources": {},
            "artifact_revoked": {},
            "summary_revisions": {},
            "summary_sources": {},
        }

    @staticmethod
    def _prefetch_meetings_and_sources(db, project, entries, memo):
        meetings_cache = memo["meetings"]
        sources_cache = memo["sources"]
        needed_mids = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("groups"), list):
                continue
            for group in entry["groups"]:
                if not isinstance(group, dict):
                    continue
                gmid = group.get("meeting_id")
                if gmid and gmid not in seen:
                    seen.add(gmid)
                    needed_mids.append(gmid)
        if not needed_mids:
            return
        if not memo.get("meetings_complete"):
            miss_m = [mid for mid in needed_mids if mid not in meetings_cache]
            if miss_m:
                for mid in miss_m:
                    meetings_cache[mid] = None
                for offset in range(0, len(miss_m), 400):
                    chunk = miss_m[offset:offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for row_id, raw in db.execute(
                        f"SELECT id, data FROM records WHERE kind='wb_meeting' AND id IN ({placeholders})",
                        chunk,
                    ):
                        m = json.loads(raw)
                        if m.get("project_id") == project:
                            meetings_cache[row_id] = m
        if not memo.get("sources_complete"):
            miss_s = [mid for mid in needed_mids if mid not in sources_cache]
            if miss_s:
                prefix = project + ":"
                for mid in miss_s:
                    sources_cache[mid] = None
                src_keys = [prefix + mid for mid in miss_s]
                for offset in range(0, len(src_keys), 400):
                    chunk = src_keys[offset:offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for row_id, raw in db.execute(
                        f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                        [_SOURCE, *chunk],
                    ):
                        sources_cache[row_id[len(prefix):]] = json.loads(raw)

    @staticmethod
    def _prefetch_artifact_caches(db, project, entries, memo):
        art_sources = memo["artifact_sources"]
        art_revoked = memo["artifact_revoked"]
        prefix = project + ":"
        needed_gids = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("groups"), list):
                continue
            for group in entry["groups"]:
                if not isinstance(group, dict):
                    continue
                gmid = group.get("meeting_id")
                grant_id = group.get("grant_id")
                if not gmid or not grant_id:
                    continue
                gid = f"{prefix}{gmid}:{grant_id}"
                if gid not in seen:
                    seen.add(gid)
                    needed_gids.append(gid)
                if group.get("archive_used") and group.get("archive_version") is not None:
                    arc = f"{gid}:archive:{group['archive_version']}"
                    if arc not in seen:
                        seen.add(arc)
                        needed_gids.append(arc)
        if not needed_gids:
            return
        if not memo.get("artifact_sources_complete"):
            miss_a = [k for k in needed_gids if k not in art_sources]
            if miss_a:
                for k in miss_a:
                    art_sources[k] = None
                for offset in range(0, len(miss_a), 400):
                    chunk = miss_a[offset:offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for row_id, raw in db.execute(
                        f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                        [_ARTIFACT_SOURCE, *chunk],
                    ):
                        art_sources[row_id] = json.loads(raw)
        if not memo.get("artifact_revoked_complete"):
            miss_r = [k for k in needed_gids if k not in art_revoked]
            if miss_r:
                for k in miss_r:
                    art_revoked[k] = False
                for offset in range(0, len(miss_r), 400):
                    chunk = miss_r[offset:offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for (row_id,) in db.execute(
                        f"SELECT id FROM records WHERE kind=? AND id IN ({placeholders})",
                        [_ARTIFACT_REVOKED, *chunk],
                    ):
                        art_revoked[row_id] = True

    @staticmethod
    def _prefetch_segments(db, entries, seg_cache, *, include_dependencies=True, include_details=False):
        needed = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("groups"), list):
                continue
            for group in entry["groups"]:
                if not isinstance(group, dict):
                    continue
                gmid = group.get("meeting_id")
                if not gmid:
                    continue
                for ref in (group.get("quotes") if isinstance(group.get("quotes"), list) else ()):
                    if isinstance(ref, dict) and not ref.get("summary_anchor") and "segment_id" in ref:
                        pair = (gmid, ref["segment_id"])
                        if pair not in seg_cache:
                            needed.append(pair)
                if include_dependencies and isinstance(group.get("dependencies"), dict):
                    for sid in group["dependencies"]:
                        if isinstance(sid, str) and not sid.startswith("summary:"):
                            pair = (gmid, sid)
                            if pair not in seg_cache:
                                needed.append(pair)
                if include_details and isinstance(group.get("details"), list):
                    for detail in group["details"]:
                        if not isinstance(detail, dict):
                            continue
                        for ref in (detail.get("quotes") if isinstance(detail.get("quotes"), list) else ()):
                            if isinstance(ref, dict) and not ref.get("summary_anchor") and "segment_id" in ref:
                                pair = (gmid, ref["segment_id"])
                                if pair not in seg_cache:
                                    needed.append(pair)
        if not needed:
            return
        uniq_pairs = list(dict.fromkeys(needed))
        full_id_to_pair = {}
        full_ids = []
        for pair in uniq_pairs:
            seg_cache[pair] = None
            fid = f"{pair[0]}:{pair[1]}"
            full_id_to_pair[fid] = pair
            full_ids.append(fid)
        for offset in range(0, len(full_ids), 400):
            chunk = full_ids[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row_id, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                chunk,
            ):
                seg = json.loads(raw)
                if seg.get("type") == "transcript.final" and not seg.get("transcript_disputed"):
                    pair = full_id_to_pair.get(row_id)
                    if pair is not None:
                        seg_cache[pair] = seg

    def _preload_project_validation_caches(
        self, db, project, memo, *, include_snapshots=False, all_meetings=None, seg_stats=None
    ):
        prefix, upper = project + ":", project + ";"
        if all_meetings is None:
            all_meetings = [
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT data FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.project_id')=?",
                    (project,),
                )
            ]
        meetings_by_id = memo["meetings"]
        for m in all_meetings:
            meetings_by_id[m["id"]] = m
        memo["meetings_complete"] = True
        sources_by_mid = memo["sources"]
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_SOURCE, prefix, upper),
        ):
            sources_by_mid[row_id[len(prefix):]] = json.loads(raw)
        memo["sources_complete"] = True
        art_sources = memo["artifact_sources"]
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_ARTIFACT_SOURCE, prefix, upper),
        ):
            art_sources[row_id] = json.loads(raw)
        memo["artifact_sources_complete"] = True
        art_revoked = memo["artifact_revoked"]
        for (row_id,) in db.execute(
            "SELECT id FROM records WHERE kind=? AND id>=? AND id<?",
            (_ARTIFACT_REVOKED, prefix, upper),
        ):
            art_revoked[row_id] = True
        memo["artifact_revoked_complete"] = True
        if include_snapshots:
            if seg_stats is None:
                seg_stats = self._view_segment_stats(db)
            snapshots_by_mid = memo["snapshots"]
            for m in all_meetings:
                mid = m["id"]
                total, last_seq, _ = seg_stats.get(mid, (0, 0, 0))
                snapshots_by_mid[mid] = {
                    "transcript_epoch": m.get("transcript_revision_epoch", 0),
                    "total": total,
                    "last_seq": last_seq,
                }
        return all_meetings, seg_stats

    @staticmethod
    def _hotwords_epoch(db, *, for_cache=False):
        if not for_cache:
            row = db.execute("SELECT token FROM wb_business_memory_epoch WHERE id=1").fetchone()
            return row[0] if row else ""
        # An older writer can remove triggers while this process is running.
        # Its commit invalidates the cache once, but subsequent local writes
        # cannot be tracked until startup reinstalls the missing triggers.
        row = db.execute(_MEMORY_EPOCH_SQL, _MEMORY_EPOCH_TRIGGERS).fetchone()
        return row[0] if row else None

    @staticmethod
    def _view_cache_epochs(db):
        row = db.execute(_VIEW_CACHE_EPOCHS_SQL, _VIEW_CACHE_EPOCHS_PARAMS).fetchone()
        return (row[0], row[1]) if row else (None, None)

    @staticmethod
    def _seg_stats_epoch(db):
        row = db.execute(_SEG_STATS_EPOCH_SQL, _SEG_STATS_EPOCH_PARAMS).fetchone()
        return row[0] if row else None

    def _cached_view_segment_stats(self, db, *, seg_epoch=_UNSET, ext_ver=None, expected_version=None):
        if seg_epoch is _UNSET:
            seg_epoch = self._seg_stats_epoch(db)
        if seg_epoch is not None:
            if ext_ver is None:
                self.store.sync_external_version()
                cur_ext = getattr(self.store, "external_version", 0)
            else:
                cur_ext = ext_ver
            with self._seg_stats_cache_lock:
                cached = self._seg_stats_cache
                if cached is not None and cached[0] == cur_ext and cached[1] == seg_epoch:
                    return cached[2]
        stats = self._view_segment_stats(db)
        if (
            expected_version is not None
            and seg_epoch is not None
            and ext_ver is not None
            and self.store.sync_external_version() == expected_version
            and getattr(self.store, "external_version", 0) == ext_ver
        ):
            with self._seg_stats_cache_lock:
                if (
                    self.store.write_version == expected_version
                    and getattr(self.store, "external_version", 0) == ext_ver
                ):
                    self._seg_stats_cache = (ext_ver, seg_epoch, stats)
        return stats

    @staticmethod
    def _view_segment_stats(db):
        # Per-meeting totals are part of the settings response. Aggregate
        # changes in different meetings can cancel each other out.
        return {
            r[0]: (int(r[1] or 0), int(r[2] or 0), int(r[3] or 0))
            for r in db.execute(
                """SELECT meeting_id, COUNT(*), COALESCE(MAX(event_seq), 0), COALESCE(SUM(text_len), 0)
                   FROM wb_segment_meta
                   WHERE type='transcript.final' AND transcript_disputed=0
                   GROUP BY meeting_id"""
            )
        }

    def _migrate_artifact_sources(self, db):
        marker = "finished_memory_source_receipts_v1"
        if self._read(db, "wb_schema", marker):
            return
        # Only attest a *recorded*, presently valid grant. Never infer history
        # from entry text, a learning job, or the current master switch.
        for key, raw in db.execute("SELECT id,data FROM records WHERE kind=?", (_SOURCE,)).fetchall():
            project, mid = key.split(":", 1)
            source = json.loads(raw)
            self._remember_source_receipt(db, key, self._meeting(db, project, mid), source, migrating=True)
        self.store._put(db, "wb_schema", marker, {"complete": True})

    def _remember_source_receipt(self, db, key, meeting, source, *, migrating=False):
        if (not isinstance(source, dict) or not isinstance(source.get("grant_id"), str) or not source["grant_id"]
                or not isinstance(source.get("recipient_id"), str) or not source["recipient_id"]
                or "permission" not in source or not meeting):
            return
        project = meeting["project_id"]
        config = self._config(db, project)
        if migrating and source.get("automatic", True) and config.get("recipient_id") != source["recipient_id"]:
            # Current recipient policy cannot retrospectively prove which automatic-learning
            # permission was in force for a different, possibly legacy recipient.
            return
        if not self._source_allowed(source, {**config, "recipient_id": source["recipient_id"]}, meeting):
            return
        # Immutable evidence of the original authority. Archive scope is versioned
        # separately: an expanded archive grant does not rewrite a transcript grant.
        receipt = {k: source[k] for k in ("recipient_id", "grant_id", "permission", "automatic") if k in source}
        if source.get("automatic", True) and "learn_future" not in config and not config.get("learn_completed"):
            receipt["legacy_model_required"] = True
        gid = key + ":" + source["grant_id"]
        db.execute("INSERT OR IGNORE INTO records(kind,id,data) VALUES (?,?,?)",
                   (_ARTIFACT_SOURCE, gid, json.dumps(receipt)))
        if source.get("allow_archive_sources") and source.get("archive_version") is not None:
            arc = gid + ":archive:" + str(source["archive_version"])
            db.execute("INSERT OR IGNORE INTO records(kind,id,data) VALUES (?,?,?)",
                       (_ARTIFACT_SOURCE, arc, '{"allowed":true}'))

    def _revoke_artifact_sources(self, db, key, *, archive_only=False, erase=False):
        rows = db.execute("SELECT id FROM records WHERE kind=? AND id>=? AND id<?",
                          (_ARTIFACT_SOURCE, key + ":", key + ";")).fetchall()
        for (gid,) in rows:
            if archive_only and ":archive:" not in gid[len(key)+1:]:
                continue
            if erase:
                self._delete(db, _ARTIFACT_SOURCE, gid)
                self._delete(db, _ARTIFACT_REVOKED, gid)
            else:
                self.store._put(db, _ARTIFACT_REVOKED, gid, {"revoked": True})

    def _artifact_source(self, db, project, meeting, group, *, memo=None):
        if not meeting or meeting["state"] != "ended" or meeting.get("mode") == "demo":
            return None
        mid = meeting["id"]
        key = _entry_key(project, mid)
        if memo is not None and "sources" in memo:
            sources_cache = memo["sources"]
            if mid in sources_cache:
                source = sources_cache[mid]
            elif memo.get("sources_complete"):
                source = None
            else:
                source = self._read(db, _SOURCE, key)
                sources_cache[mid] = source
        else:
            source = self._read(db, _SOURCE, key)
        if not source or source.get("excluded") or source.get("reopen_id") or not group.get("grant_id"):
            return None
        gid = key + ":" + group["grant_id"]
        if memo is not None and "artifact_sources" in memo:
            art_sources = memo["artifact_sources"]
            if gid in art_sources:
                receipt = art_sources[gid]
            elif memo.get("artifact_sources_complete"):
                receipt = None
            else:
                receipt = self._read(db, _ARTIFACT_SOURCE, gid)
                art_sources[gid] = receipt
        else:
            receipt = self._read(db, _ARTIFACT_SOURCE, gid)
        if not receipt:
            return None
        if memo is not None and "artifact_revoked" in memo:
            art_revoked = memo["artifact_revoked"]
            if gid in art_revoked:
                revoked = art_revoked[gid]
            elif memo.get("artifact_revoked_complete"):
                revoked = False
            else:
                revoked = bool(self._read(db, _ARTIFACT_REVOKED, gid))
                art_revoked[gid] = revoked
        else:
            revoked = bool(self._read(db, _ARTIFACT_REVOKED, gid))
        if revoked:
            return None
        if (source.get("grant_id") == group["grant_id"] and
                (source.get("permission") != receipt.get("permission") or source.get("recipient_id") != receipt.get("recipient_id"))):
            return None  # Same grant identity with contradictory current attributes is not proof.
        if receipt.get("permission") != self._permission(meeting):
            return None
        perms = meeting.get("permissions") or {}
        if receipt.get("legacy_model_required") and not (
                has_consent_receipt(meeting) and perms.get("model") and perms.get("model_recipient") == receipt["recipient_id"]):
            return None
        if group.get("archive_used"):
            version = group.get("archive_version")
            if version is None:
                return None
            arc = gid + ":archive:" + str(version)
            if memo is not None and "artifact_sources" in memo:
                art_sources = memo["artifact_sources"]
                if arc in art_sources:
                    arc_ok = bool(art_sources[arc])
                elif memo.get("artifact_sources_complete"):
                    arc_ok = False
                else:
                    arc_rec = self._read(db, _ARTIFACT_SOURCE, arc)
                    art_sources[arc] = arc_rec
                    arc_ok = bool(arc_rec)
            else:
                arc_ok = bool(self._read(db, _ARTIFACT_SOURCE, arc))
            if not arc_ok:
                return None
            if memo is not None and "artifact_revoked" in memo:
                art_revoked = memo["artifact_revoked"]
                if arc in art_revoked:
                    arc_rev = art_revoked[arc]
                elif memo.get("artifact_revoked_complete"):
                    arc_rev = False
                else:
                    arc_rev = bool(self._read(db, _ARTIFACT_REVOKED, arc))
                    art_revoked[arc] = arc_rev
            else:
                arc_rev = bool(self._read(db, _ARTIFACT_REVOKED, arc))
            if arc_rev:
                return None
            return {**receipt, "allow_archive_sources": True, "archive_version": version}
        return receipt

    def _fence_legacy_auto_sources(self, db):
        marker = "memory_unrecorded_source_authorization_v1"
        if self._read(db, "wb_schema", marker):
            return
        # Old versions deleted the exclusion row when re-opening a meeting.
        # A missing source AND job no longer distinguish that history from a
        # never-selected one. Pre-upgrade active meetings may encounter new
        # automatic settings on close, even if nothing was enabled at upgrade.
        # For ended meetings, fence only the existing legacy automatic scope.
        db.execute("""
            INSERT INTO records(kind,id,data)
            SELECT ?, json_extract(meeting.data,'$.project_id') || ':' || meeting.id,
                   json_object('excluded',json('false'), 'reopen_id',lower(hex(randomblob(16))),
                               'reopen_reason','legacy_unrecorded')
            FROM records AS meeting
            LEFT JOIN records AS settings ON settings.kind=?
                AND settings.id=json_extract(meeting.data,'$.project_id')
            WHERE meeting.kind='wb_meeting'
              AND json_type(meeting.data,'$.project_id')='text'
              AND COALESCE(json_extract(meeting.data,'$.mode'),'')!='demo'
              AND (
                json_extract(meeting.data,'$.state')='active'
                OR (
                    json_extract(meeting.data,'$.state')='ended'
                    AND json_extract(settings.data,'$.enabled')=1
                    AND json_extract(settings.data,'$.learn_future') IS NOT 0
                    AND (
                        json_extract(settings.data,'$.learn_completed')=1
                        OR (
                            COALESCE(json_extract(meeting.data,'$.ended_at'),0)
                                >= COALESCE(json_extract(settings.data,'$.enabled_since'),0)
                            AND (
                                json_extract(settings.data,'$.learn_future')=1
                                OR (json_type(settings.data,'$.learn_future') IS NULL
                                    AND json_extract(meeting.data,'$.permissions.model')=1)
                            )
                        )
                    )
                )
              )
              AND NOT EXISTS (
                SELECT 1 FROM records AS current
                WHERE current.kind IN (?,?)
                  AND current.id=json_extract(meeting.data,'$.project_id') || ':' || meeting.id
              )
            """, (_SOURCE, _SETTINGS, _SOURCE, _JOB))
        self.store._put(db, "wb_schema", marker, {"complete": True})

    @staticmethod
    def _read(db, kind, key):
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _delete(db, kind, key):
        db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, key))

    @staticmethod
    def _project_rows(db, kind, project):
        prefix = project + ":"
        return [json.loads(row[0]) for row in db.execute(
            "SELECT data FROM records WHERE kind=? AND id>=? AND id<?",
            (kind, prefix, project + ";"),
        )]

    def _owner(self, db, principal):
        project = principal["project_id"]
        self.store._acl(db, principal, project, {"owner"})
        return project

    def _config(self, db, project):
        return self._read(db, _SETTINGS, project) or {
            "enabled": False, "recipient_id": "", "epoch": "", "enabled_since": 0,
            "realtime": False, "history": False, "memory_revision": "", "learning_paused": False,
        }

    def index_status(self, db, project):
        """Bounded local evidence only. Never reindex or refresh a recipient grant here."""
        try:
            if not self._config(db, project)["enabled"]:
                return "disabled"
            indexed = db.execute("""SELECT entry_id FROM wb_business_memory_terms INDEXED BY idx_bm_terms_entry
                                    WHERE project=? LIMIT 1""", (project,)).fetchone()
            if indexed and not self._read_entries(db, project, [indexed[0]]):
                return "unavailable"
            latest = db.execute("""SELECT data FROM records INDEXED BY idx_bm_entry_active_updated
                WHERE kind='wb_business_memory_entry' AND json_extract(data,'$.status')='active'
                  AND substr(id, 1, instr(id, ':') - 1)=? AND NOT coalesce(json_extract(data,'$.quality_only'), 0)
                ORDER BY json_extract(data,'$.updated_at') DESC, id LIMIT 1""", (project,)).fetchone()
            if latest:
                entry = json.loads(latest[0])
                actual = db.execute("SELECT prefix FROM wb_business_memory_terms WHERE project=? AND entry_id=?",
                                    (project, entry["id"]))
                if {row[0] for row in actual} != _index_prefixes(entry):
                    return "unavailable"
            return "available"
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return "unavailable"

    @staticmethod
    def _permission(meeting):
        permission = meeting.get("permissions") or {}
        return permission.get("memory_source_version", permission.get("updated_at"))

    def _current_model_allowed(self, db, meeting):
        return self.wb.meeting_model_allowed(db, meeting)

    def _source_allowed(self, source, config, meeting):
        if source and source.get("reopen_id"):
            return False  # Eligible to authorize; never an existing source grant.
        # Older automatic jobs relied on this meeting's model permission.
        # Explicit history and future-learning grants are separate authorities.
        if (source and meeting and source.get("automatic", True)
                and "learn_future" not in config and not config.get("learn_completed")):
            permission = meeting.get("permissions") or {}
            if (not has_consent_receipt(meeting) or not permission.get("model")
                    or permission.get("model_recipient") != config["recipient_id"]):
                return False
        return bool(source and not source.get("excluded") and meeting
                    and meeting["state"] == "ended" and meeting.get("mode") != "demo"
                    and source["recipient_id"] == config["recipient_id"]
                    and source["permission"] == self._permission(meeting))

    def _meeting(self, db, project, mid):
        meeting = self._read(db, "wb_meeting", mid)
        return meeting if meeting and meeting["project_id"] == project else None

    @staticmethod
    def _active(config, recipient_id, *, realtime=False):
        return bool(config["enabled"] and recipient_id and config["recipient_id"] == recipient_id
                    and (not realtime or config["realtime"]))

    def _current_recipient_id(self, db):
        ask = getattr(self.wb, "meeting_ask", None)
        if ask is None:
            return None
        settings = getattr(ask, "settings", None)
        if settings is not None and not settings.current.model.enabled:
            return ""
        info = ask._recipient(db)
        return info["recipient_id"] if info else ""

    def _recipient_ready_for_auto_schedule(self, db, config):
        configured_recipient = config.get("recipient_id") or ""
        if not re.fullmatch(r"[a-f0-9]{64}", configured_recipient):
            return bool(configured_recipient)
        active_recipient = self._current_recipient_id(db)
        return active_recipient is None or bool(active_recipient and configured_recipient == active_recipient)

    def _quality_trial(self):
        return self.wb.capabilities.get("memory_learning_quality_trial") is True

    def _learning_revision(self):
        return QUALITY_REVISION if self._quality_trial() else _LEARNING_REVISION

    @staticmethod
    def _revisions_version(archive):
        if "revisions_version" in archive:
            return archive["revisions_version"]
        return _token(json.dumps(archive.get("manual_revisions", ()), sort_keys=True))

    def _archive_sources(self, db, meeting):
        source = self._read(db, _SOURCE, _entry_key(meeting["project_id"], meeting["id"]))
        if source and source.get("allow_archive_sources") is True:
            return self.wb.memory_learning_sources(db, meeting)
        return {"version": "", "summary_hints": [], "manual_revisions": [], "verification_hints": []}

    def _quality_snapshot(self, db, meeting, config, *, base_refs=None, source=None):
        if source is None:
            key = _entry_key(meeting["project_id"], meeting["id"])
            source = self._read(db, _SOURCE, key) or {}
        base = base_refs if base_refs is not None else self._snapshot(db, meeting)
        return {**base,
                "archive_version": source.get("archive_version", "initial") if source.get("allow_archive_sources") else "",
                "corrections_version": config.get("corrections_version", "")}

    def refresh_learning_sources(self, db, meeting, *, invalidated_revisions=()):
        project, mid = meeting["project_id"], meeting["id"]
        key = _entry_key(project, mid)
        config = self._config(db, project)
        source = self._read(db, _SOURCE, key)
        if source and source.get("reopen_id"):
            return
        if invalidated_revisions:
            self._strip_source(db, project, mid, summary_revisions=invalidated_revisions)
            job = self._read(db, _JOB, key)
            if job and job.get("learning_revision") == QUALITY_REVISION:
                if job["status"] == "running" and job.get("dispatched"):
                    self._cancel(db, project, mid, error="outcome_unknown")
                else:
                    self._clear_drafts(job)
                    job.update(lease="", dispatched=False)
                    if job["status"] == "running":
                        job["status"] = "queued"
                    self.store._put(db, _JOB, key, job)
        if not (source and source.get("allow_archive_sources")):
            return
        archive = self._archive_sources(db, meeting)
        version = archive["version"]
        if source.get("archive_version") == version:
            return
        rev_version = self._revisions_version(archive)
        job = self._read(db, _JOB, key)
        revisions_changed = (
            bool(invalidated_revisions)
            or (source.get("archive_revisions_version") is not None
                and source.get("archive_revisions_version") != rev_version)
            or (source.get("archive_revisions_version") is None and bool(archive.get("manual_revisions")))
        )
        if job and job.get("status") == "done" and not revisions_changed:
            return
        updated_source = {**source, "archive_version": version, "archive_revisions_version": rev_version}
        self.store._put(db, _SOURCE, key, updated_source)
        if (self._quality_trial() and config["enabled"] and job
                and self._recipient_ready_for_auto_schedule(db, config)
                and self._source_allowed(updated_source, config, meeting)):
            self._schedule(db, key, meeting, config, self._quality_snapshot(db, meeting, config))

    @staticmethod
    def _learning_interface(address):
        # Rebuild the target from allowlisted components only. A custom gateway
        # may embed a credential in the path, even if the URL itself is valid.
        try:
            url = urlsplit(address)
            host = (url.hostname or "").encode("idna").decode("ascii")
            port = url.port
        except (ValueError, UnicodeError):
            return None
        if url.scheme not in {"http", "https"} or not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
            return None
        if ":" in host:
            host = f"[{host}]"
        origin = f"{url.scheme}://{host}" + (f":{port}" if port else "")
        path = url.path.rstrip("/")
        return origin + (path if path in {"", "/v1", "/zen/go/v1", "/inference/go/openai/v1"}
                         else "（自定义路径已隐藏）")

    def _learning_target(self, recipient, model):
        interface = self._learning_interface(recipient["base_url"])
        if not interface or (model.api_key and model.api_key in interface):
            return None
        name = recipient["name"]
        if (model.api_key and model.api_key in name) or not re.fullmatch(r"[\w./+ :@-]+", name) or "://" in name:
            name = "当前模型"
        return {"recipient_interface": interface, "recipient_name": name}

    def _reopened_learning(self, db, meeting, config, marker, job, recipient, model):
        # Removing an exclusion never implied consent, regardless of the old
        # job state or the project's broad/forward-looking settings.
        job = job or {}
        result = {"state": self._failure_state(job) if self._requires_scoped_retry(job) else "needs_source_authorization",
                  "requires_source_authorization": True}
        if marker.get("reopen_reason") == "legacy_unrecorded":
            result["source_authorization_reason"] = "legacy_unrecorded"
        if job.get("status") == "done":
            result["previous_completed"] = True
        if config.get("learning_paused"):
            return {**result, "paused": True}
        refs = self._quality_snapshot(db, meeting, config)
        if not refs["total"] or job.get("status") in {"queued", "running", "paused"}:
            return result
        target = self._learning_target(recipient, model)
        if not target:
            return result
        return {**result, **target, "restart_required": True, "uses_archive": False,
                "retry_token": _token(json.dumps([
                    "reopen", meeting["project_id"], meeting["id"], marker["reopen_id"],
                    recipient["recipient_id"], config["epoch"], self._permission(meeting),
                    job.get("created_at"), job.get("status"), job.get("retry_generation"), refs,
                ], sort_keys=True))}

    def _meeting_learning(self, db, project, mid):
        """Owner-only projection. A missing historical receipt never grants permission."""
        meeting = self._meeting(db, project, mid)
        require(meeting, "会议不存在", 404)
        require(meeting["state"] == "ended", "只可查看已结束会议的学习情况", 409)
        config = self._config(db, project)
        key = _entry_key(project, mid)
        source = self._read(db, _SOURCE, key)
        recipient = self.wb.meeting_ask._recipient(db, allow_write=False)
        model = self.wb.provider_settings.current.model
        if (not self._quality_trial() or not recipient or not model.enabled or not model.configured
                or not self._active(config, recipient["recipient_id"])
                or meeting.get("mode") == "demo" or (source and source.get("excluded"))):
            return {"state": "unauthorized"}
        source_allowed = self._source_allowed(source, config, meeting)
        job = self._read(db, _JOB, key)
        if source and source.get("reopen_id"):
            return self._reopened_learning(db, meeting, config, source, job, recipient, model)

        def unverified():
            if not source_allowed or not source.get("grant_id"):
                return {"state": "unauthorized"}
            result = {"state": "unknown"}
            if config.get("learning_paused"):
                return {**result, "paused": True}
            # A legacy receipt is not permission to replace active work, or
            # to carry a different meeting's or recipient's job forward.
            if job and (job.get("meeting_id") != mid or job.get("recipient_id") != recipient["recipient_id"]
                        or job.get("status") not in {"done", "cancelled", "failed"}
                        or self._at_collection_limit(job)):
                return result
            refs = self._quality_snapshot(db, meeting, config, source=source)
            target = self._learning_target(recipient, model)
            if not refs["total"] or not target:
                return result
            uses_archive = bool(source.get("allow_archive_sources"))
            if uses_archive:
                # Completed jobs retain their published archive version.
                # A new confirmation must describe what will be sent now.
                refs["archive_version"] = self._archive_sources(db, meeting)["version"]
            previous = job or {}
            return {**result, **target, "restart_required": True, "uses_archive": uses_archive,
                    "retry_token": _token(json.dumps([
                        "unverified", project, mid, source["grant_id"], recipient["recipient_id"],
                        config["epoch"], self._permission(meeting), target, uses_archive, refs,
                        previous.get("created_at"), previous.get("status"), previous.get("retry_generation"),
                        previous.get("learning_revision"), previous.get("review_pipeline"), previous.get("error"),
                    ], sort_keys=True))}

        if (not job or job.get("learning_revision") != QUALITY_REVISION
                or job.get("review_pipeline") != REVIEW_PIPELINE or job.get("meeting_id") != mid):
            return unverified()
        if job.get("recipient_id") != recipient["recipient_id"]:
            return {"state": "unauthorized"}
        status = job.get("status")
        grant_id = source.get("grant_id") if source_allowed else None
        same_grant = bool(grant_id and job.get("grant_id") == grant_id)
        if not same_grant and not self._requires_scoped_retry(job):
            return {"state": "unauthorized"}
        result = {}
        for field in ("previous_attempt_outcome", "previous_recipient_outcome", "previous_completed"):
            if job.get(field):
                result[field] = job[field]
        if job.get("initial_failure"):
            result["initial_failure"] = job["initial_failure"]["state"]
        if status != "failed" and job.get("epoch") != config["epoch"]:
            # A pending scoped retry never inherits a later settings epoch.
            if job.get("scoped_retry") and status in {"queued", "running", "paused"}:
                return {**result, "state": "failed", "authorization_changed": True}
            return {"state": "unauthorized"}
        if status == "done":
            current = self._current_job(db, project, config, job)
            published = job.get("review_completed")
            if published is None or self._unclassified_empty_run(job):
                return unverified()
            if not current:
                return {**result, "state": "historical", "published": published}
            if published:
                return {**result, "state": "done", "published": published}
            return {**result, "state": "empty"}
        if status == "failed":
            result["state"] = self._failure_state(job)
            if job.get("error") == "retry_authorization_changed":
                result["authorization_changed"] = True
            refs = self._quality_snapshot(db, meeting, config)
            if not grant_id:
                # Explicit confirmation may reauthorize this one transcript, not
                # resurrect an archived-material grant from an excluded version.
                refs["archive_version"] = ""
            same_basis = all(job.get(field) == value for field, value in refs.items())
            restart = not same_grant or not same_basis
            if not same_basis:
                result["source_changed"] = True
            if config.get("learning_paused"):
                result["paused"] = True
                return result
            if (self._requires_scoped_retry(job) and refs["total"]
                    and (restart or not self._at_collection_limit(job))):
                target = self._learning_target(recipient, model)
                if not target:
                    return result
                # This receipt is a compare-and-swap, not permission. Bind the
                # past attempt and every field of the currently proposed scope.
                uses_archive = bool(grant_id and source.get("allow_archive_sources"))
                result["retry_token"] = _token(json.dumps([
                    project, mid, job.get("grant_id"), job["recipient_id"], job["epoch"], job.get("created_at"),
                    config["epoch"], job.get("retry_generation"), job["error"], target["recipient_interface"],
                    grant_id, self._permission(meeting), uses_archive, refs,
                ], sort_keys=True))
                result.update(target)
                result["uses_archive"] = uses_archive
                if restart:
                    result["restart_required"] = True
                if not grant_id:
                    result["requires_source_authorization"] = True
            return result
        if status == "paused":
            return {**result, "state": "paused"}
        if status == "cancelled":
            return unverified()
        if not self._current_job(db, project, config, job):
            return {"state": "unknown"}
        if status == "running" and job.get("dispatched"):
            # Reading must not reclaim a lease, especially during another live meeting.
            if job.get("deadline", 0) <= time.time():
                return {**result, "state": "outcome_unknown"}
            return {**result, "state": "running"}
        if status in {"queued", "running"}:
            if config.get("learning_paused"):
                return {**result, "state": "paused"}
            # The scheduler yields globally. Never expose another project's activity.
            if db.execute("""SELECT 1 FROM records WHERE kind='wb_meeting'
                    AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')='active'
                    LIMIT 1""", (project,)).fetchone():
                return {**result, "state": "waiting_live"}
            return {**result, "state": "preparing" if status == "running" else "queued"}
        return {"state": "unknown"}

    def meeting_learning(self, principal, mid):
        with self.store.read_transaction() as db:
            return self._meeting_learning(db, self._owner(db, principal), mid)

    def retry_meeting_learning(self, principal, mid, token):
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            current = self._meeting_learning(db, project, mid)
            require(token and current.get("retry_token") == token, "学习状态、依据或授权已变化，请刷新后确认", 409)
            meeting = self._meeting(db, project, mid)
            config = self._config(db, project)
            key = _entry_key(project, mid)
            source = self._read(db, _SOURCE, key) or {}
            reopened = bool(source.get("reopen_id"))
            if current.get("requires_source_authorization"):
                self._authorize_source(db, key, meeting, config, allow_archive_sources=False)
            elif current["state"] == "unknown" and current["uses_archive"]:
                archive = self._archive_sources(db, meeting)
                source.update(archive_version=archive["version"],
                              archive_revisions_version=self._revisions_version(archive))
                self.store._put(db, _SOURCE, key, source)
                self._remember_source_receipt(db, key, meeting, source)
            self._schedule(db, key, meeting, config, self._quality_snapshot(db, meeting, config),
                           explicit=True, scoped_retry=True, reopen_confirmed=reopened,
                           unverified_confirmed=current["state"] == "unknown")
            result = self._meeting_learning(db, project, mid)
            require(result["state"] in {"queued", "waiting_live"}, "学习未能重新排队", 409)
        if hasattr(self.wb, "_notify_work"):
            self.wb._notify_work("learning")
        return result

    @staticmethod
    def _failure_state(job):
        error = job.get("error")
        if error == "retry_authorization_changed":
            return job.get("prior_retry_outcome", "failed")
        return "outcome_unknown" if error in {"interrupted", "stopped", "outcome_unknown"} else "failed"

    def _begin_retry(self, job):
        # Preserve just the first automatic failure on this job, never request or response content.
        if job.get("explicit") is False and "initial_failure" not in job:
            job["initial_failure"] = {"state": self._failure_state(job), "reason": job.get("error"),
                                      "phase": job.get("collection_failure", {}).get("phase")}
        outcome = self._failure_state(job)
        if job.get("explicit") is True and job.get("previous_attempt_outcome") != "outcome_unknown":
            job["previous_attempt_outcome"] = outcome
        job["prior_retry_outcome"] = outcome
        job["retry_generation"] = uuid4().hex
        job.pop("collection_failure", None)

    @staticmethod
    def _clear_drafts(job):
        for field in ("candidates", "reviewed", "review_index", "manual_cursor", "summary_cursor", "leased_phase",
                      "topics_grouped", "nomination_count", "topics_unreviewed",
                      "collection_failure", "review_incomplete", "collection_counts", "review_repair_counts",
                      "chapter_ranges", "chapter_index", "chapter_drafts",
                      "direct_done", "direct_results", "direct_rejected",
                      "direct_fallback_attempted", "force_chapter"):
            job.pop(field, None)

    def _upgrade_legacy_job(self, db, key, job, config, *, explicit=None, paused=False, paused_by_user=None):
        """Reschedule a legacy rev!=QUALITY_REVISION job cleanly when quality_trial is enabled."""
        project = key.split(":", 1)[0]
        mid = job["meeting_id"]
        try:
            meeting = self._meeting(db, project, mid)
        except LiveError:
            self._cancel(db, project, mid)
            return
        source = self._read(db, _SOURCE, key)
        if not (self._source_allowed(source, config, meeting) and source["grant_id"] == job.get("grant_id")):
            self._cancel(db, project, mid)
            return
        self._schedule(
            db, key, meeting, config, self._quality_snapshot(db, meeting, config),
            explicit=bool(job.get("explicit")) if explicit is None else explicit,
        )
        upgraded = self._read(db, _JOB, key)
        if upgraded and paused and upgraded["status"] == "queued":
            upgraded.update(status="paused")
            if paused_by_user is not None:
                if paused_by_user:
                    upgraded["paused_by_user"] = True
                else:
                    upgraded.pop("paused_by_user", None)
            self.store._put(db, _JOB, key, upgraded)

    @staticmethod
    def _requires_scoped_retry(job):
        return bool(job and job.get("status") == "failed"
                    and job.get("error") in _SCOPED_RETRY_ERRORS)

    def _cancel(self, db, project, meeting_id, *, error=None):
        key = project + ":" + meeting_id
        job = self._read(db, _JOB, key)
        if job and (job["status"] in {"queued", "running", "paused"} or
                    job["status"] == "failed" and job.get("learning_revision") == QUALITY_REVISION):
            if error is None:
                if job["status"] == "running" and job.get("dispatched"):
                    error = "outcome_unknown"
                elif self._requires_scoped_retry(job):
                    error = job["error"]  # Drop drafts, not the prior failed/unknown handoff.
                elif job.get("scoped_retry"):
                    error = "retry_authorization_changed"
            if job.get("learning_revision") == QUALITY_REVISION:
                limit = ({field: job["collection_failure"].get(field) for field in ("phase", "reason")}
                         if self._at_collection_limit(job) else None)
                self._clear_drafts(job)
                if limit:
                    job["collection_failure"] = limit
            job.update(status="failed" if error else "cancelled", error=error, lease="", dispatched=False)
            self.store._put(db, _JOB, key, job)

    def recover(self, db):
        self._sync_dirty_seg_refs(db)
        if self._needs_seg_ref_rebuild(db):
            self._rebuild_seg_refs(db)
        for key, data in db.execute(
            "SELECT id,data FROM records WHERE kind='wb_business_memory_job' AND json_extract(data,'$.status')='running'"
        ).fetchall():
            job = json.loads(data)
            if job["status"] == "running":
                dispatched = job.get("dispatched", False)
                if dispatched and job.get("review_pipeline") == REVIEW_PIPELINE:
                    self._record_quality_failure(db, key, job, "interrupted")
                elif (not dispatched and self._quality_trial()
                      and (job.get("learning_revision") != QUALITY_REVISION
                           or job.get("review_pipeline") != REVIEW_PIPELINE)):
                    project = key.split(":", 1)[0]
                    self._upgrade_legacy_job(db, key, job, self._config(db, project), explicit=True)
                else:
                    if dispatched and job.get("learning_revision") == QUALITY_REVISION:
                        self._clear_drafts(job)
                    job.update(status="failed" if dispatched else "queued",
                               error="interrupted" if dispatched else None, lease="", dispatched=False)
                    self.store._put(db, _JOB, key, job)
        self._recover_fact_jobs(db)
        self._reconcile_v31_restrictions_on_init(db)

    _DEFAULT_V31_CAPABILITIES = {
        "in_meeting_local": True,
        "in_meeting_model": True,
        "live_reminder": True,
        "post_meeting_extract": True,
        "post_meeting_delta": True,
        "history_catalog": True,
        "local_timeline": True,
        "ask_evolution": True,
        "pause_new_learning": False,
    }

    @classmethod
    def _normalize_v31_capabilities_patch(cls, capabilities=None, assist_scopes=None):
        patch = {}
        if isinstance(assist_scopes, dict):
            if "post_meeting" in assist_scopes:
                patch["post_meeting_extract"] = bool(assist_scopes["post_meeting"])
            if "context_directory" in assist_scopes:
                patch["history_catalog"] = bool(assist_scopes["context_directory"])
            if "in_meeting_local" in assist_scopes:
                patch["in_meeting_local"] = bool(assist_scopes["in_meeting_local"])
            if "in_meeting_model" in assist_scopes:
                patch["in_meeting_model"] = bool(assist_scopes["in_meeting_model"])
            if "post_meeting_delta" in assist_scopes:
                patch["post_meeting_delta"] = bool(assist_scopes["post_meeting_delta"])
            if "local_timeline" in assist_scopes:
                patch["local_timeline"] = bool(assist_scopes["local_timeline"])
            if "ask_evolution" in assist_scopes:
                patch["ask_evolution"] = bool(assist_scopes["ask_evolution"])
        if isinstance(capabilities, dict):
            if "live_reminder" in capabilities and capabilities["live_reminder"] is not None:
                lr = bool(capabilities["live_reminder"])
                patch["live_reminder"] = lr
                if capabilities.get("in_meeting_local") is None:
                    patch["in_meeting_local"] = lr
                if capabilities.get("in_meeting_model") is None:
                    patch["in_meeting_model"] = lr
            for k in cls._DEFAULT_V31_CAPABILITIES:
                if k in capabilities and capabilities[k] is not None and k != "live_reminder":
                    patch[k] = bool(capabilities[k])
        return patch

    def _effective_v31_capabilities(self, config):
        assist_on = bool(
            self._memory_evolution_enabled()
            and config.get("enabled")
            and config.get("cross_meeting_assist")
        )
        if not assist_on:
            return {
                "in_meeting_local": False,
                "in_meeting_model": False,
                "live_reminder": False,
                "post_meeting_extract": False,
                "post_meeting_delta": False,
                "history_catalog": False,
                "local_timeline": False,
                "ask_evolution": False,
                "pause_new_learning": bool(config.get("learning_paused")),
            }
        out = dict(self._DEFAULT_V31_CAPABILITIES)
        stored = config.get("v31_capabilities")
        if isinstance(stored, dict):
            for k in out:
                if k in stored and isinstance(stored[k], bool):
                    out[k] = stored[k]
        scopes = config.get("assist_scopes")
        if isinstance(scopes, dict) and scopes:
            if scopes.get("post_meeting") is False:
                out["post_meeting_extract"] = False
            if scopes.get("context_directory") is False:
                out["history_catalog"] = False
            if scopes.get("in_meeting_local") is False:
                out["in_meeting_local"] = False
            if scopes.get("in_meeting_model") is False:
                out["in_meeting_model"] = False
        if out.get("pause_new_learning") or config.get("learning_paused"):
            out["pause_new_learning"] = True
            out["post_meeting_extract"] = False
        out["live_reminder"] = bool(out["in_meeting_local"] or out["in_meeting_model"])
        return out

    def _consent_mode(self, config):
        if config.get("enabled") and config.get("cross_meeting_assist"):
            return "enabled"
        if config.get("cross_meeting_revoked"):
            return "revoked"
        return "legacy"

    def configure(self, principal, recipient_id, enabled, *, realtime=False, history=False,
                  learn_completed=None, learn_future=None, allow_archive_sources=None, connection=None,
                  artifact_contract=None, cross_meeting_assist=None, assist_scopes=None,
                  capabilities=None, keep_legacy_scope=None, include_view=True):
        with (nullcontext(connection) if connection is not None else self.store.transaction()) as db:
            project = self._owner(db, principal)
            config = self._config(db, project)
            was_assist_on = bool(config.get("enabled") and config.get("cross_meeting_assist"))
            cap_patch = self._normalize_v31_capabilities_patch(capabilities, assist_scopes)
            if allow_archive_sources is not None:
                require(self._quality_trial(), "当前版本不支持学习纪要修订", 409)
                require(enabled or not allow_archive_sources, "开启记忆后才能授权学习纪要", 409)
            archive_grants = []
            if allow_archive_sources is False:
                # Revocation also covers original receipts whose per-meeting raw grant
                # was subsequently replaced by a different recipient.
                db.execute("""INSERT OR IGNORE INTO records(kind,id,data)
                    SELECT ?,id,'{"revoked":true}' FROM records WHERE kind=? AND id>=? AND id<?
                    AND instr(substr(id,length(?)+2),':archive:')>0""",
                    (_ARTIFACT_REVOKED, _ARTIFACT_SOURCE, project+":", project+";", project))
                archive_grants = [(key, json.loads(data)) for key, data in db.execute(
                    """SELECT id,data FROM records WHERE kind=? AND id>? AND id<?
                       AND json_extract(data,'$.allow_archive_sources')=1""",
                    (_SOURCE, project + ":", project + ";"))]
            if enabled:
                matching = config.get("recipient_id") == recipient_id
                if realtime is None:
                    realtime = bool(matching and config.get("realtime"))
                if history is None:
                    history = bool(matching and config.get("history") and realtime)
                require(recipient_id and self.wb.capabilities.get("model_enabled"), "请先配置并启用文字模型", 409)
                require(not history or realtime, "会中查证原话需要允许使用短记忆", 400)
                settings = {"enabled": True, "recipient_id": recipient_id, "realtime": realtime, "history": history}
                same_recipient = config.get("recipient_id") == recipient_id
                if artifact_contract == 1:
                    settings["artifact_contract"] = 1
                    if not (same_recipient and config["enabled"] and config.get("artifact_contract") == 1
                            and config.get("artifact_grant")):
                        settings["artifact_grant"] = uuid4().hex
                elif not same_recipient or not config["enabled"]:
                    settings.update(artifact_contract=0, artifact_grant=None)
                if artifact_contract == 1 and not same_recipient and learn_future is None:
                    settings["learn_future"] = False
                if allow_archive_sources is not None:
                    settings["allow_archive_sources"] = bool(allow_archive_sources)
                elif config["recipient_id"] != recipient_id:
                    settings["allow_archive_sources"] = False
                if learn_completed is not None:
                    settings["learn_completed"] = learn_completed
                    if learn_future is None:
                        settings["learn_future"] = learn_completed
                elif not config["enabled"] or config["recipient_id"] != recipient_id:
                    # A new master enable is not renewed consent for the legacy
                    # background scan of all previously completed meetings.
                    settings["learn_completed"] = False
                if learn_future is not None:
                    settings["learn_future"] = bool(learn_future)
                elif config["recipient_id"] and config["recipient_id"] != recipient_id and learn_completed is None:
                    settings["learn_future"] = False
                if keep_legacy_scope is True:
                    settings["optin_dismissed_keep_old"] = True
                    settings["cross_meeting_revoked"] = False
                    if cross_meeting_assist is None:
                        cross_meeting_assist = False
                elif keep_legacy_scope is False:
                    settings["optin_dismissed_keep_old"] = False
                if cross_meeting_assist is not None:
                    settings["cross_meeting_assist"] = bool(cross_meeting_assist)
                    if cross_meeting_assist:
                        settings["cross_meeting_revoked"] = False
                        settings["optin_dismissed_keep_old"] = False
                    elif was_assist_on and keep_legacy_scope is not True:
                        settings["cross_meeting_revoked"] = True
                elif not same_recipient or not config["enabled"]:
                    settings["cross_meeting_assist"] = False
                if assist_scopes is not None:
                    settings["assist_scopes"] = {
                        str(k): bool(v) for k, v in dict(assist_scopes).items()
                    }
                elif cross_meeting_assist is False or not same_recipient or not config["enabled"]:
                    if "assist_scopes" in config or cross_meeting_assist is False:
                        settings["assist_scopes"] = {}
                if cap_patch:
                    merged_caps = dict(self._DEFAULT_V31_CAPABILITIES)
                    if same_recipient and isinstance(config.get("v31_capabilities"), dict):
                        merged_caps.update(config["v31_capabilities"])
                    merged_caps.update(cap_patch)
                    settings["v31_capabilities"] = merged_caps
                    if "pause_new_learning" in cap_patch:
                        settings["learning_paused"] = bool(cap_patch["pause_new_learning"])
                elif cross_meeting_assist is False or not same_recipient or not config["enabled"]:
                    if "v31_capabilities" in config:
                        settings["v31_capabilities"] = {}
                if not archive_grants and all(config.get(key) == value for key, value in settings.items()):
                    return self._view(db, project, recipient_id) if include_view else None
                same_active_period = config["enabled"] and config["recipient_id"] == recipient_id
                enabling_future = settings.get("learn_future") is True and not (
                    same_active_period and config.get("learn_future") is True
                )
                if settings.get("learn_completed") is False:
                    config["scan_after"] = None
                if settings.get("learn_completed", config.get("learn_completed")) and (
                    not config.get("learn_completed") or not same_active_period or
                    settings.get("allow_archive_sources", config.get("allow_archive_sources")) != config.get("allow_archive_sources")
                ):
                    config["scan_after"] = ""
                next_paused = settings.get(
                    "learning_paused",
                    config.get("learning_paused", False) if same_active_period else False,
                )
                config.update(settings, epoch=uuid4().hex,
                              learning_paused=next_paused,
                              enabled_since=time.time() if (not same_active_period or enabling_future) else config["enabled_since"])
            elif config["enabled"] or (allow_archive_sources is False and
                                      (config.get("allow_archive_sources") or archive_grants)) or keep_legacy_scope is not None:
                revoked_assist = bool(was_assist_on or config.get("cross_meeting_revoked"))
                config.update(enabled=False, artifact_contract=0, artifact_grant=None,
                              cross_meeting_assist=False, assist_scopes={}, v31_capabilities={},
                              cross_meeting_revoked=revoked_assist,
                              optin_dismissed_keep_old=bool(keep_legacy_scope) if keep_legacy_scope is not None else bool(config.get("optin_dismissed_keep_old")),
                              learning_paused=False, epoch=uuid4().hex)
                if allow_archive_sources is False:
                    config["allow_archive_sources"] = False
            else:
                return self._view(db, project, recipient_id) if include_view else None
            self.store._put(db, _SETTINGS, project, config)
            eff_caps = self._effective_v31_capabilities(config)
            if not eff_caps["in_meeting_local"]:
                self._retract_project_reminders_in(db, project, reason="consent_or_capability_disabled")
            if was_assist_on and not (config.get("enabled") and config.get("cross_meeting_assist")):
                self._purge_ask_turns_for_consent_revocation_in(db, project)
                self._record_cleanup_task_in(
                    db, project,
                    target_kind="consent_revocation",
                    target_id="cross_meeting_assist",
                    label="跨会辅助撤权清理",
                    forgotten_ids=(),
                    verify_immediately=True,
                )
                ask = getattr(self.wb, "meeting_ask", None)
                if ask is not None and hasattr(ask, "refresh_artifact_turns"):
                    self.store.notify_after_commit(db, lambda: ask.refresh_artifact_turns(project))
            for key, source in archive_grants:
                mid = key.split(":", 1)[1]
                self._revoke_artifact_sources(db, key, archive_only=True)
                source.pop("allow_archive_sources")
                source.pop("archive_version", None)
                self.store._put(db, _SOURCE, key, source)
                self._clear_v31_lookup_cache()
                self._strip_source(db, project, mid, archive_only=True)
                self._cancel(db, project, mid)
                if enabled and self._read(db, _JOB, key):
                    meeting = self._meeting(db, project, mid)
                    if self._source_allowed(source, config, meeting):
                        self.schedule(db, meeting)
            if enabled and allow_archive_sources is True:
                grants = db.execute("SELECT id,data FROM records WHERE kind=? AND id>? AND id<?",
                                    (_SOURCE, project + ":", project + ";")).fetchall()
                for key, encoded_grant in grants:
                    source = json.loads(encoded_grant)
                    meeting = self._meeting(db, project, key.split(":", 1)[1])
                    if not source.get("allow_archive_sources") and self._source_allowed(source, config, meeting):
                        self._authorize_source(db, key, meeting, config, automatic=source.get("automatic", True),
                                               allow_archive_sources=True)
            for job in self._project_rows(db, _JOB, project):
                if job["recipient_id"] != config["recipient_id"]:
                    self._cancel(db, project, job["meeting_id"])
                elif job["status"] == "running" and job.get("dispatched"):
                    self._cancel(db, project, job["meeting_id"], error="outcome_unknown")
                elif job["status"] in {"queued", "running", "paused"}:
                    if job.get("scoped_retry"):
                        self._cancel(db, project, job["meeting_id"], error="retry_authorization_changed")
                        continue
                    key = project + ":" + job["meeting_id"]
                    source = self._read(db, _SOURCE, key) or {}
                    auto_paused = config.get("learn_future") is False and source.get("automatic", True)
                    resume = enabled and not config.get("learning_paused") and not auto_paused
                    if (enabled and self._quality_trial()
                            and (job.get("learning_revision") != QUALITY_REVISION
                                 or job.get("review_pipeline") != REVIEW_PIPELINE)):
                        self._upgrade_legacy_job(
                            db, key, job, config, explicit=True, paused=not resume,
                            paused_by_user=bool(config.get("learning_paused") and not auto_paused),
                        )
                        continue
                    if resume or not enabled or auto_paused:
                        job.pop("paused_by_user", None)
                    elif enabled and config.get("learning_paused"):
                        job["paused_by_user"] = True
                    job.update(epoch=config["epoch"], status="queued" if resume else "paused", lease="", dispatched=False)
                    self.store._put(db, _JOB, key, job)
            self._reconcile_fact_jobs_on_configure(db, project, config, enabled=enabled)
            self._invalidate_project_issue_caches(db, project)
            view = self._view(db, project, recipient_id) if include_view else None
            if hasattr(self.wb, "_notify_work"):
                # The settings API can own an outer transaction. A worker on another
                # connection must see the new consent before consuming its one wake.
                self.store.notify_after_commit(db, lambda: self.wb._notify_work("learning"))
        return view

    def exclude(self, principal, meeting_id, excluded):
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            meeting = self._meeting(db, project, meeting_id)
            require(meeting is not None, "会议已不可用", 404)
            require(
                meeting["state"] not in {"deleting", "delete_failed"},
                "会议正在删除，暂不可修改记忆排除状态",
                409,
                code="meeting_deletion_fenced",
            )
            require(meeting["state"] in {"active", "ended"}, "会议已不可用", 404)
            key = project + ":" + meeting_id
            source = self._read(db, _SOURCE, key)
            if excluded:
                self._revoke_artifact_sources(db, key)
                source = {"excluded": True, "recipient_id": "", "permission": None}
                self._cancel(db, project, meeting_id)
                job = self._read(db, _JOB, key)
                if self._requires_scoped_retry(job):
                    # Exclusion invalidates all previews, even a preview that
                    # was already proposing a new source grant before exclusion.
                    job["retry_generation"] = uuid4().hex
                    self.store._put(db, _JOB, key, job)
                self._strip_source(db, project, meeting_id)
                self._cancel_fact_job(db, project, meeting_id)
                self._purge_v31_meeting(db, project, meeting_id, delete_job=False)
            elif source and source.get("excluded"):
                # Retain eligibility separately from a source grant. Deleting
                # this row would let a later scan or meeting end use broad consent.
                self.store._put(db, _SOURCE, key, {"excluded": False, "reopen_id": uuid4().hex})
                self._clear_v31_lookup_cache()
                return {"excluded": False}
            else:
                return {"excluded": False}
            self.store._put(db, _SOURCE, key, source)
            self._clear_v31_lookup_cache()
            return {"excluded": True}

    def backfill(self, principal, recipient_id, meeting_ids, *, allow_archive_sources=False, include_view=True):
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            config = self._config(db, project)
            require(self._active(config, recipient_id), "请先为当前文字模型开启记忆", 409)
            require(0 < len(meeting_ids) <= 60, "请选择 1～60 场会议", 400)
            require(not allow_archive_sources or self._quality_trial(), "当前版本不支持学习纪要修订", 409)
            require(not config.get("learning_paused"), "学习队列已暂停；补学不会恢复队列", 409)
            unique_mids = list(dict.fromkeys(meeting_ids))
            keys = [project + ":" + mid for mid in unique_mids]
            mid_ph = ",".join("?" for _ in unique_mids)
            meetings_map = {}
            for mid, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_meeting' AND id IN ({mid_ph})",
                unique_mids,
            ):
                m_row = json.loads(raw)
                if m_row.get("project_id") == project:
                    meetings_map[mid] = m_row
            sources_map, jobs_map = {}, {}
            for kind, key, raw in db.execute(
                f"SELECT kind, id, data FROM records WHERE kind IN (?,?) AND id IN ({mid_ph})",
                (_SOURCE, _JOB, *keys),
            ):
                if kind == _SOURCE:
                    sources_map[key] = json.loads(raw)
                else:
                    jobs_map[key] = json.loads(raw)
            seg_snaps = {}
            seg_epoch = self._seg_stats_epoch(db)
            if seg_epoch is not None:
                self.store.sync_external_version()
                cur_ext = getattr(self.store, "external_version", 0)
                with self._seg_stats_cache_lock:
                    cached_stats = self._seg_stats_cache
                    if cached_stats is not None and cached_stats[0] == cur_ext and cached_stats[1] == seg_epoch:
                        stats_dict = cached_stats[2]
                        for mid in unique_mids:
                            total, last_seq, _ = stats_dict.get(mid, (0, 0, 0))
                            seg_snaps[mid] = (total, last_seq)
            if not seg_snaps:
                for mid, cnt, max_seq in db.execute(
                    f"""SELECT meeting_id, COUNT(*), COALESCE(MAX(event_seq), 0)
                        FROM wb_segment_meta
                        WHERE meeting_id IN ({mid_ph}) AND type='transcript.final' AND transcript_disputed=0
                        GROUP BY meeting_id""",
                    unique_mids,
                ):
                    seg_snaps[mid] = (int(cnt or 0), int(max_seq or 0))
            quality_trial = self._quality_trial()
            selected = []
            for mid in unique_mids:
                meeting = meetings_map.get(mid)
                require(meeting and meeting["state"] == "ended" and meeting.get("mode") != "demo",
                        "只可补学已完成的会议", 409)
                key = project + ":" + mid
                source = sources_map.get(key)
                require(not source or not source.get("excluded"), "请先取消这场会议的学习排除", 409)
                require(not (source and source.get("reopen_id") and quality_trial),
                        "请在本场学习状态中核对学习范围并单独授权", 409)
                existing = jobs_map.get(key)
                if existing and existing.get("recipient_id") == recipient_id and (
                        self._requires_scoped_retry(existing)
                        or existing.get("scoped_retry") and existing.get("status") in {"queued", "running", "paused"}):
                    raise LiveError("本场上次学习未完成，请在本场学习状态中确认重发，不会自动补学", 409)
                if existing and existing.get("recipient_id") != recipient_id:
                    require(existing.get("status") != "running", "上一接收方任务尚未停止，未提交所选补学", 409)
                total, last_seq = seg_snaps.get(mid, (0, 0))
                refs = {
                    "transcript_epoch": meeting.get("transcript_revision_epoch", 0),
                    "total": total,
                    "last_seq": last_seq,
                }
                require(refs["total"], "所选会议暂无定稿转写", 409)
                selected.append((key, meeting, refs, source, existing, bool(existing and existing.get("recipient_id") != recipient_id)))
            for key, meeting, refs, source, existing, new_recipient in selected:
                updated_source = self._authorize_source(
                    db, key, meeting, config,
                    allow_archive_sources=allow_archive_sources,
                    existing_source=source,
                )
                self._schedule(
                    db, key, meeting, config, refs,
                    explicit=True, recipient_backfill=True,
                    prefetched_source=updated_source, prefetched_job=existing,
                )
                if new_recipient:
                    replacement = self._read(db, _JOB, key)
                    require(replacement and replacement.get("recipient_id") == recipient_id and replacement["status"] == "queued",
                            "未能为当前接收方建立补学任务，请刷新后核对", 409)
            view = self._view(db, project, recipient_id) if include_view else None
        if hasattr(self.wb, "_notify_work"):
            self.wb._notify_work("learning")
        return view

    def control_learning(self, principal, recipient_id, action, *, include_view=True):
        """Pause, resume, or immediately stop background learning without disabling memory usage."""
        require(action in {"pause", "resume", "stop"}, "不支持的学习队列操作", 400)
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            config = self._config(db, project)
            require(self._active(config, recipient_id), "请先为当前文字模型开启记忆", 409)
            paused = action in {"pause", "stop"}
            config["learning_paused"] = paused
            self.store._put(db, _SETTINGS, project, config)
            now = time.time()
            for job in self._project_rows(db, _JOB, project):
                if job.get("recipient_id") != recipient_id:
                    continue
                mid = job["meeting_id"]
                key = project + ":" + mid
                if paused:
                    if job["status"] == "queued" or (job["status"] == "running" and not job.get("dispatched")):
                        job.update(status="paused", paused_by_user=True, lease="", dispatched=False)
                        self.store._put(db, _JOB, key, job)
                    elif action == "stop" and job["status"] == "running" and job.get("dispatched"):
                        if job.get("review_pipeline") == REVIEW_PIPELINE:
                            self._record_quality_failure(db, key, job, "stopped")
                        else:
                            self._cancel(db, project, mid, error="stopped")
                else:
                    if job["status"] == "paused":
                        if not job.get("paused_by_user"):
                            continue
                        source = self._read(db, _SOURCE, key) or {}
                        if config.get("learn_future") is False and source.get("automatic", True) and not job.get("scoped_retry"):
                            continue
                        if job.get("scoped_retry") and not self._current_job(db, project, config, job):
                            self._cancel(db, project, mid, error="retry_authorization_changed")
                            continue
                        if (self._quality_trial()
                                and (job.get("learning_revision") != QUALITY_REVISION
                                     or job.get("review_pipeline") != REVIEW_PIPELINE)):
                            self._upgrade_legacy_job(db, key, job, config)
                            continue
                        job.pop("paused_by_user", None)
                        job.update(status="queued", lease="", dispatched=False, after=now)
                        self.store._put(db, _JOB, key, job)
                    # An interrupted delivery is not just a paused, unsent task.
                    # Only the per-meeting, current-scope retry receipt may restart it.
            self._control_fact_jobs(db, project, config, recipient_id, action=action, paused=paused, now=now)
            view = self._view(db, project, recipient_id) if include_view else None
        if not paused and hasattr(self.wb, "_notify_work"):
            self.wb._notify_work("learning")
        return view

    def _authorize_source(self, db, key, meeting, config, *, automatic=False, allow_archive_sources=False,
                          existing_source=_UNSET):
        source = self._read(db, _SOURCE, key) if existing_source is _UNSET else existing_source
        if automatic and source and source.get("reopen_id"):
            return source
        if not self._source_allowed(source, config, meeting) or not source.get("grant_id"):
            source = {"recipient_id": config["recipient_id"], "excluded": False, "automatic": automatic,
                      "permission": self._permission(meeting), "grant_id": uuid4().hex}
        else:
            source = dict(source)
            if not automatic:
                source["automatic"] = False
        if allow_archive_sources and not source.get("allow_archive_sources"):
            archive = self.wb.memory_learning_sources(db, meeting)
            source["allow_archive_sources"] = True
            source["archive_version"] = archive["version"]
            source["archive_revisions_version"] = self._revisions_version(archive)
        self.store._put(db, _SOURCE, key, source)
        self._remember_source_receipt(db, key, meeting, source)
        self._clear_v31_lookup_cache()
        return source

    def _meeting_local_only_blocked(self, meeting) -> bool:
        active_fn = getattr(self.wb, "_is_meeting_local_only_active", None)
        restricted_fn = getattr(self.wb, "_has_unapproved_local_only_segments", None)
        if active_fn is None or restricted_fn is None:
            from live.workbench import Workbench

            active_fn = active_fn or Workbench._is_meeting_local_only_active
            restricted_fn = restricted_fn or Workbench._has_unapproved_local_only_segments
        return bool(active_fn(meeting) or restricted_fn(meeting))

    def schedule(self, db, meeting, *, history_backfill=False):
        """Called after archiving finalized speech, inside the same transaction."""
        if meeting["state"] != "ended" or meeting.get("mode") == "demo":
            return
        if self._meeting_local_only_blocked(meeting):
            return
        project, mid = meeting["project_id"], meeting["id"]
        key = project + ":" + mid
        # Read the live settings and this meeting's source grant together.
        # An absent settings record has the same disabled default as _config.
        row = db.execute("""SELECT c.data,s.data FROM records AS c
            LEFT JOIN records AS s ON s.kind=? AND s.id=?
            WHERE c.kind=? AND c.id=?""", (_SOURCE, key, _SETTINGS, project)).fetchone()
        config = json.loads(row[0]) if row else None
        if not config or not config["enabled"] or not self._recipient_ready_for_auto_schedule(db, config):
            return
        source = json.loads(row[1]) if row[1] else None
        if source and (source.get("excluded") or source.get("reopen_id")):
            return
        if config.get("learn_future") is False and (not source or source.get("automatic", True)):
            return
        if not self._source_allowed(source, config, meeting):
            if self._memory_evolution_enabled() and config.get("cross_meeting_assist"):
                if self._read(db, _FACT_JOB, key):
                    return
            elif self._quality_trial() and self._read(db, _JOB, key):
                return
            broad_consent = config.get("learn_completed") is True
            future_consent = (config.get("learn_future") is True
                              and (meeting.get("ended_at") or 0) >= config["enabled_since"])
            legacy_consent = (not source and "learn_future" not in config
                              and (meeting.get("ended_at") or 0) >= config["enabled_since"]
                              and self._current_model_allowed(db, meeting))
            if not (broad_consent or future_consent or legacy_consent):
                return
            self._authorize_source(db, key, meeting, config, automatic=True,
                                   allow_archive_sources=self._quality_trial() and config.get("allow_archive_sources") is True)
        elif (self._quality_trial() and (config.get("learn_completed") is True or config.get("learn_future") is True)
              and config.get("allow_archive_sources") is True and not source.get("allow_archive_sources")
              and source.get("automatic", True)):
            self._authorize_source(db, key, meeting, config, automatic=True, allow_archive_sources=True)
        if self._memory_evolution_enabled() and config.get("cross_meeting_assist"):
            self._schedule_fact_job_in(db, meeting, explicit=False)
            return
        refs = self._snapshot(db, meeting)
        if refs["total"] or self._read(db, _JOB, key):
            self._schedule(db, key, meeting, config, refs, history_backfill=history_backfill)

    def _scan_history_page(self, db, project, config):
        if not config.get("learn_completed") or config.get("scan_after") is None:
            return
        rows = db.execute("""SELECT id, data FROM records WHERE kind='wb_meeting' AND id>?
            AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')='ended'
            ORDER BY id LIMIT ?""", (config["scan_after"], project, _HISTORY_SCAN_PAGE)).fetchall()
        for row in rows:
            self.schedule(db, json.loads(row["data"]), history_backfill=True)
        config["scan_after"] = rows[-1]["id"] if len(rows) == _HISTORY_SCAN_PAGE else None
        self.store._put(db, _SETTINGS, project, config)

    @staticmethod
    def _snapshot(db, meeting):
        mid = meeting["id"]
        row = db.execute("""SELECT count(*), coalesce(max(event_seq), 0)
            FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.final' AND transcript_disputed=0""",
            (mid,)).fetchone()
        return {"transcript_epoch": meeting.get("transcript_revision_epoch", 0),
                "total": int(row[0] or 0), "last_seq": int(row[1] or 0)}

    def _schedule(self, db, key, meeting, config, refs, *, explicit=False, scoped_retry=False,
                  recipient_backfill=False, reopen_confirmed=False, unverified_confirmed=False, history_backfill=False,
                  prefetched_source=_UNSET, prefetched_job=_UNSET):
        is_backfill = bool(history_backfill or recipient_backfill)
        meeting_ended_at = float(meeting.get("ended_at") or meeting.get("created_at") or 0)
        revision = self._learning_revision()
        if prefetched_source is not _UNSET and prefetched_job is not _UNSET:
            old, source = prefetched_job, prefetched_source
        else:
            records = {kind: json.loads(data) for kind, data in db.execute(
                "SELECT kind,data FROM records WHERE kind IN (?,?) AND id=?", (_JOB, _SOURCE, key)
            )}
            old, source = records.get(_JOB), records.get(_SOURCE)
        if revision == QUALITY_REVISION and "archive_version" not in refs:
            refs = self._quality_snapshot(db, meeting, config, base_refs=refs, source=source or {})
        same_recipient = old and old["recipient_id"] == config["recipient_id"]
        fresh_recipient = bool(recipient_backfill and old and not same_recipient and old.get("status") != "running")
        if self._requires_scoped_retry(old) and not (scoped_retry or fresh_recipient):
            return
        if (old and old.get("scoped_retry") and old["status"] in {"queued", "running", "paused"}
                and not (scoped_retry or fresh_recipient)):
            return
        if (revision == QUALITY_REVISION and not explicit and config.get("learn_future") is False
                and source.get("automatic", True)):
            return
        same_grant = same_recipient and old.get("grant_id") == source["grant_id"]
        same = same_grant and all(old.get(field) == value for field, value in refs.items())
        current_revision = old is not None and old.get("learning_revision") == revision
        outdated_trial = revision == QUALITY_REVISION and old and (
            old.get("review_pipeline") != REVIEW_PIPELINE or self._unclassified_empty_run(old))
        if (revision == QUALITY_REVISION and not explicit and old and current_revision
                and old.get("review_pipeline") != REVIEW_PIPELINE
                and same_grant and (old["status"] != "done" or same)):
            return
        if same and current_revision and old["status"] in {"queued", "running", "done"}:
            if unverified_confirmed and old["status"] != "done":
                return
            if (old["status"] == "running" or not (outdated_trial or unverified_confirmed)
                    or old["status"] == "done" and not explicit):
                return
        if same and current_revision and self._at_collection_limit(old):
            # The unchanged snapshot would hit the same deterministic limit
            # after sending the same collection window again.
            return
        if (scoped_retry and same and current_revision and old["status"] == "failed"
                and old.get("review_pipeline") == REVIEW_PIPELINE):
            candidates = old.get("candidates", [])
            resumable = sorted((i for i, candidate in enumerate(candidates)
                                if candidate.get("outcome") in {"failed", "deferred"}),
                               key=lambda i: candidates[i]["outcome"] == "deferred")
            for i in resumable[:_MAX_REVIEW_TOPICS]:
                candidates[i]["outcome"] = "pending"
            self._begin_retry(old)
            old.pop("backfill", None)
            old.update(status="queued", lease="", error=None, explicit=True, dispatched=False,
                       review_index=0, direct_done=False, after=time.time(),
                       meeting_ended_at=meeting_ended_at,
                       scoped_retry=True, epoch=config["epoch"])
            self.store._put(db, _JOB, key, old)
            return
        if scoped_retry and not (reopen_confirmed or unverified_confirmed or
                                 same_recipient and current_revision and self._requires_scoped_retry(old)):
            return
        if (revision == QUALITY_REVISION and old and old.get("learning_revision") == QUALITY_REVISION
                and old["status"] == "running"):
            # The current worker will release its lease once the disposition
            # of the in-flight HTTP request is known.
            return
        if same_recipient and (old.get("error") in {"outcome_unknown", "interrupted", "stopped"}
                               or old["status"] == "running" and old.get("dispatched")) and not explicit:
            err = old.get("error") if old.get("error") in {"interrupted", "stopped"} else "outcome_unknown"
            if old["status"] == "running" or err == "outcome_unknown":
                self._cancel(db, meeting["project_id"], meeting["id"], error=err)
            return
        if same_grant and old["status"] == "running" and old.get("dispatched"):
            return
        if not explicit and ((same and current_revision and not (outdated_trial and old["status"] == "queued")) or
                             (revision == QUALITY_REVISION and old and not current_revision and old["status"] == "done"
                              and same_grant and all(old.get(field) == refs[field] for field in
                                                     ("transcript_epoch", "total", "last_seq")))):
            return
        # A changed revision receives a fresh event sequence. Resume from the
        # last committed batch and leave unchanged earlier segments in place.
        cursor = old["cursor"] if revision != QUALITY_REVISION and same_grant and current_revision else 0
        recheck = dict(old.get("recheck", {})) if cursor else {}
        recheck.update(meeting.pop("memory_recheck", {}))
        processed = 0
        if cursor:
            mid = meeting["id"]
            processed = db.execute("""SELECT count(*) FROM records WHERE kind='wb_segment' AND id>? AND id<?
                AND json_extract(data,'$.type')='transcript.final'
                AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)
                AND json_extract(data,'$.event_seq')<=?""", (mid + ":", mid + ";", cursor)).fetchone()[0]
        needs_work = processed < refs["total"] or recheck or revision == QUALITY_REVISION
        next_status = ("done" if not needs_work
                       else "paused" if (not explicit and config.get("learning_paused"))
                       else "queued")
        retry_receipt = {}
        if old and old.get("previous_recipient_outcome"):
            retry_receipt["previous_recipient_outcome"] = old["previous_recipient_outcome"]
        if ((fresh_recipient or reopen_confirmed and not same_recipient) and self._requires_scoped_retry(old)
                and retry_receipt.get("previous_recipient_outcome") != "outcome_unknown"):
            retry_receipt["previous_recipient_outcome"] = self._failure_state(old)
        if old and (old.get("previous_completed") or reopen_confirmed and old.get("status") == "done"):
            retry_receipt["previous_completed"] = True
        if scoped_retry:
            if same_recipient and self._requires_scoped_retry(old):
                self._begin_retry(old)
                for field in ("initial_failure", "prior_retry_outcome", "retry_generation", "previous_attempt_outcome"):
                    if field in old:
                        retry_receipt[field] = old[field]
            retry_receipt["scoped_retry"] = True
        self.store._put(db, _JOB, key, {
            **retry_receipt, **refs, "meeting_id": meeting["id"], "project_id": meeting["project_id"],
            "recipient_id": config["recipient_id"], "epoch": config["epoch"],
            "grant_id": source["grant_id"],
            "learning_revision": revision,
            "status": next_status,
            **({"paused_by_user": True} if next_status == "paused" else {}),
            "processed": processed, "cursor": cursor, "error": None, "recheck": recheck,
            "lease": "", "dispatched": False, "created_at": time.time(),
            "backfill": is_backfill, "meeting_ended_at": meeting_ended_at,
            **({"explicit": explicit, "review_pipeline": REVIEW_PIPELINE} if revision == QUALITY_REVISION else {}),
            "after": time.time() + (0 if explicit else 6),
        })

    @staticmethod
    def _at_collection_limit(job):
        return (job.get("status") == "failed" and job.get("review_pipeline") == REVIEW_PIPELINE
                and job.get("collection_failure", {}).get("reason") in {"collection_limit", "review_limit"})

    @staticmethod
    def _unclassified_empty_run(job):
        # Completed runs predating the new evidence diagnostics can be retried
        # on request. Do not requeue them automatically or hide saved memories.
        return (job.get("status") == "done" and job.get("review_completed") == 0
                and "collection" not in job.get("review_diagnostics", {}))

    @staticmethod
    def _learning_blocked(db):
        return db.execute(
            "SELECT 1 FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='active' LIMIT 1"
        ).fetchone() is not None

    @staticmethod
    def _claim_sort_key(row):
        is_backfill = bool(row.get("backfill"))
        created_at = float(row.get("created_at") or 0)
        mid = row.get("meeting_id", "")
        if bool(row.get("explicit")) and not is_backfill:
            return (0, created_at, 0.0, mid)
        if not is_backfill:
            ended_at = float(row.get("meeting_ended_at") or created_at)
            return (1, -ended_at, created_at, mid)
        return (2, created_at, 0.0, mid)

    def claim(self, actor, recipient_id):
        with self.store.read_transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent"})
            config = self._config(db, project)
            if not self._active(config, recipient_id) or config.get("learning_paused") or self._learning_blocked(db):
                return None
            needs_scan = bool(config.get("learn_completed") and config.get("scan_after") is not None)
            if not needs_scan:
                now = time.time()
                has_job = db.execute(
                    """SELECT 1 FROM records
                       WHERE kind='wb_business_memory_job'
                         AND json_extract(data,'$.status') IN ('queued','running')
                         AND id>=? AND id<?
                         AND (
                             (json_extract(data,'$.status')='queued' AND coalesce(json_extract(data,'$.after'),0)<=?)
                             OR (json_extract(data,'$.status')='running' AND coalesce(json_extract(data,'$.deadline'),0)<=?)
                         )
                       LIMIT 1""",
                    (project + ":", project + ";", now, now),
                ).fetchone()
                if not has_job:
                    return None
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent"})
            config = self._config(db, project)
            if not self._active(config, recipient_id) or config.get("learning_paused") or self._learning_blocked(db):
                return None
            self._scan_history_page(db, project, config)
            now = time.time()
            prefix = project + ":"
            active_jobs = [
                json.loads(raw)
                for row_id, raw in db.execute(
                    """SELECT id, data FROM records
                       WHERE kind='wb_business_memory_job'
                         AND json_extract(data,'$.status') IN ('queued','running')"""
                ).fetchall()
                if row_id.startswith(prefix)
            ]
            for job in sorted(active_jobs, key=self._claim_sort_key):
                mid = job["meeting_id"]
                key = project + ":" + mid
                if job["status"] == "running" and job.get("deadline", 0) <= now:
                    # A process may have exited after dispatch. There is no
                    # automatic resend when delivery cannot be determined.
                    if job.get("dispatched"):
                        if job.get("review_pipeline") == REVIEW_PIPELINE and self._current_job(db, project, config, job):
                            self._record_quality_failure(db, key, job, "outcome_unknown")
                        else:
                            self._cancel(db, project, mid, error="outcome_unknown")
                    else:
                        job.update(status="queued", lease="")
                        self.store._put(db, _JOB, key, job)
                    continue
                if job["status"] != "queued" or job["after"] > now:
                    continue
                if (job.get("learning_revision") == QUALITY_REVISION
                        and job.get("review_pipeline") != REVIEW_PIPELINE):
                    self._cancel(db, project, mid, error=job.get("error"))
                    continue
                if not self._current_job(db, project, config, job):
                    self._cancel(db, project, mid)
                    if job.get("learning_revision") == QUALITY_REVISION:
                        meeting = self._meeting(db, project, mid)
                        source = self._read(db, _SOURCE, key)
                        if self._source_allowed(source, config, meeting) and source["grant_id"] == job["grant_id"]:
                            self._schedule(db, key, meeting, config, self._quality_snapshot(db, meeting, config),
                                           explicit=bool(job.get("explicit")))
                    continue
                quality = self._quality_trial() and job.get("learning_revision") == QUALITY_REVISION
                if not self._quality_trial() and job.get("learning_revision") == QUALITY_REVISION:
                    continue
                if self._quality_trial() and not quality:
                    self._upgrade_legacy_job(db, key, job, config, explicit=True)
                    continue
                meeting = self._meeting(db, project, mid)
                if (quality and job.get("archive_version")
                        and meeting.get("summary", {}).get("state") in {"pending", "running"}
                        and now < job["created_at"] + SUMMARY_WAIT_SECONDS):
                    continue
                archive = self._archive_sources(db, meeting) if quality else None
                if quality:
                    work = self._claim_direct(db, project, key, job, meeting, now, archive)
                    if work:
                        return work
                    continue
                if job.get("learning_revision") != self._learning_revision() and not self._quality_trial():
                    job.update(learning_revision=self._learning_revision(), cursor=0, processed=0)
                lower, upper = mid + ":", mid + ";"
                segment_limit = _TOPIC_BATCH_SEGMENTS if quality else _MAX_BATCH_SEGMENTS
                char_limit = _TOPIC_SCAN_CHARS if quality else _MAX_INPUT_CHARS
                limit = segment_limit + _LEARNING_CONTEXT_SEGMENTS
                if self._segment_meta_current(db, mid):
                    meta_ids = [
                        row[0]
                        for row in db.execute(
                            """SELECT id FROM wb_segment_meta
                               WHERE meeting_id=? AND id>? AND id<?
                                 AND type='transcript.final' AND transcript_disputed=0
                                 AND event_seq>?
                               ORDER BY event_seq ASC, id ASC LIMIT ?""",
                            (mid, lower, upper, job["cursor"], limit),
                        )
                    ]
                    following = self._fetch_segments_by_ids(db, meta_ids)
                else:
                    following = [json.loads(row[0]) for row in db.execute(
                        """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                           AND json_extract(data,'$.type')='transcript.final'
                           AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)
                           AND json_extract(data,'$.event_seq')>?
                           ORDER BY json_extract(data,'$.event_seq'), id LIMIT ?""",
                        (lower, upper, job["cursor"], limit),
                    )]
                pending = {sid: segment for sid, revision in job.get("recheck", {}).items()
                           if (segment := self._segment(db, mid, sid)) and segment["revision"] == revision}
                job["recheck"] = {sid: segment["revision"] for sid, segment in pending.items()}
                recheck = [segment for segment in pending.values() if segment["event_seq"] <= job["cursor"]]
                if recheck:
                    following = [min(recheck, key=self._discussion_position)]
                batch, length = [], 0
                for segment in following[:segment_limit]:
                    if batch and (segment.get("transcript_order") or following[0].get("transcript_order")):
                        # A corrected early utterance has a new event cursor but
                        # must not be joined to unrelated later discussion.
                        break
                    text = segment["text"]
                    if length + len(text) > char_limit and batch:
                        break
                    batch.append({"id": len(batch) + 1, "text": text, "segment_id": segment["segment_id"],
                                  "revision": segment["revision"], "event_seq": segment["event_seq"]})
                    length += len(text)
                if not batch:
                    if quality:
                        self._record_quality_failure(db, key, job, "request_failed")
                    else:
                        job.update(status="done", lease="")
                        self.store._put(db, _JOB, key, job)
                    continue
                previous = self._discussion_context(db, mid, following[0], before=True, meeting=meeting)
                later = self._discussion_context(db, mid, following[len(batch) - 1], before=False, meeting=meeting)
                next_id = len(batch) + 1
                before = self._learning_context(previous, next_id)[::-1]
                after = self._learning_context(later, next_id + len(before))
                meeting = self._meeting(db, project, mid)
                job.update(status="running", lease=uuid4().hex, dispatched=False, deadline=now + _LEASE_SECONDS)
                if quality:
                    job["leased_phase"] = "collect"
                self.store._put(db, _JOB, key, job)
                work = {"meeting_id": mid, "recipient_id": job["recipient_id"], "lease": job["lease"],
                        "meeting_date": _today(meeting["created_at"]), "segments": batch,
                        "before": before, "after": after, "rechecking": bool(recheck)}
                if quality:
                    work.update(phase="collect", archive=archive)
                return work if quality else {**job, **work}
            return None

    @staticmethod
    def _manual_segment(revision, number):
        return {"id": number, "segment_id": "", "summary_anchor": revision["anchor"], "revision": revision["revision"],
                "text": revision["text"], "event_seq": 0}

    @staticmethod
    def _direct_hints(archive, use_archive):
        if not use_archive or not archive:
            return [], []
        summary_hints = [hint["text"][:350] for hint in archive.get("summary_hints", ())
                         if hint.get("text") and not contains_credential_instruction(hint["text"])]
        verification_hints = [hint["text"][:350] for hint in archive.get("verification_hints", ())
                              if hint.get("text") and not contains_credential_instruction(hint["text"])]
        return summary_hints[:20], verification_hints[:12]

    def _has_disputed_final(self, db, mid):
        lower, upper = mid + ":", mid + ";"
        if not self._segment_meta_current(db, mid):
            return db.execute(
                """SELECT 1 FROM records WHERE kind='wb_segment' AND id>? AND id<?
                   AND json_extract(data,'$.type')='transcript.final'
                   AND json_extract(data,'$.transcript_disputed')=1 LIMIT 1""",
                (lower, upper),
            ).fetchone() is not None
        return db.execute(
            """SELECT 1 FROM wb_segment_meta
               WHERE meeting_id=? AND id>? AND id<?
                 AND type='transcript.final' AND transcript_disputed=1 LIMIT 1""",
            (mid, lower, upper),
        ).fetchone() is not None

    @staticmethod
    def _compute_chapter_ranges(lengths, *, force_chapter=False):
        seg_chars = sum(lengths)
        limit = CHAPTER_CHARS
        if force_chapter and seg_chars <= CHAPTER_CHARS:
            limit = max(1, min(CHAPTER_CHARS, (seg_chars + 1) // 2))
        ranges, start, size = [], 0, 0
        for idx, length in enumerate(lengths):
            if idx > start and size + length > limit:
                ranges.append([start, idx])
                start, size = idx, 0
            size += length
        if start < len(lengths):
            ranges.append([start, len(lengths)])
        if force_chapter and len(lengths) >= 2 and len(ranges) < 2:
            mid_idx = len(lengths) // 2
            ranges = [[0, mid_idx], [mid_idx, len(lengths)]]
        return ranges

    @classmethod
    def _reslice_oversized_tail_ranges(cls, lengths, ranges, chapter_index):
        total_len = len(lengths)
        if not ranges or not (0 <= chapter_index < len(ranges)):
            return ranges, False
        start, end = ranges[chapter_index]
        if not (0 <= start < end <= total_len and end - start > 1):
            return ranges, False
        if sum(lengths[start:end]) <= CHAPTER_CHARS:
            return ranges, False
        tail = [
            [start + rel_s, start + rel_e]
            for rel_s, rel_e in cls._compute_chapter_ranges(lengths[start:], force_chapter=False)
        ]
        updated = [*ranges[:chapter_index], *tail]
        return updated, updated != ranges

    def _claim_direct(self, db, project, key, job, meeting, now, archive):
        mid = meeting["id"]
        use_archive = bool(job.get("archive_version"))
        revisions = archive["manual_revisions"] if use_archive and archive else []

        # Fast pagination via wb_segment_meta when event_seq order matches discussion order.
        if self._can_use_seq_meta_order(db, mid, meeting):
            meta_rows = self._ordered_meta_rows(db, mid)
            if all(r[1] is not None for r in meta_rows):
                if not meta_rows and not revisions:
                    if self._has_disputed_final(db, mid):
                        self._record_quality_failure(db, key, job, "evidence_unavailable", phase="direct_extract")
                        return None
                    job.update(direct_done=True, direct_results=[], direct_rejected=[])
                    self._publish_direct(db, project, key, job, meeting)
                    return None
                if job.get("direct_done"):
                    self._publish_direct(db, project, key, job, meeting)
                    return None
                summary_hints, verification_hints = self._direct_hints(archive, use_archive)
                force_chapter = bool(job.get("force_chapter"))
                meta_lengths = [int(r[2] or 0) for r in meta_rows]
                total_chars = sum(meta_lengths) + sum(len(r["text"]) for r in revisions)
                if total_chars > DIRECT_MEETING_CHARS or force_chapter:
                    meta_ranges = job.get("chapter_ranges")
                    meta_chapter_index = job.get("chapter_index", 0)
                    computed_meta_ranges = not meta_ranges
                    resliced_meta_ranges = False
                    if computed_meta_ranges:
                        meta_ranges = self._compute_chapter_ranges(
                            meta_lengths,
                            force_chapter=force_chapter,
                        )
                    else:
                        meta_ranges, resliced_meta_ranges = self._reslice_oversized_tail_ranges(
                            meta_lengths, meta_ranges, meta_chapter_index,
                        )
                    if not (force_chapter and len(meta_ranges) < 2):
                        meta_chapter_drafts = job.get("chapter_drafts", [])
                        if meta_chapter_index < len(meta_ranges):
                            start, end = meta_ranges[meta_chapter_index]
                            if end <= len(meta_rows):
                                b_start = max(0, start - _LEARNING_CONTEXT_SEGMENTS)
                                a_end = min(len(meta_rows), end + _LEARNING_CONTEXT_SEGMENTS)
                                slice_ids = [r[0] for r in meta_rows[b_start:a_end]]
                                loaded = self._fetch_segments_by_ids(db, slice_ids)
                                if (
                                    len(loaded) == len(slice_ids)
                                    and not any(
                                        s.get("source") == "file" and s.get("audio_start_ms") is not None
                                        for s in loaded
                                    )
                                ):
                                    if computed_meta_ranges or resliced_meta_ranges:
                                        job["chapter_ranges"] = meta_ranges
                                        job.setdefault("chapter_index", 0)
                                        job.setdefault("chapter_drafts", [])
                                    before_raw = loaded[:start - b_start]
                                    chapter = loaded[start - b_start:end - b_start]
                                    after_raw = loaded[end - b_start:]
                                    segments = [{**seg, "id": n} for n, seg in enumerate(chapter, 1)]
                                    next_id = len(segments) + 1
                                    before = [{**seg, "id": next_id + i} for i, seg in enumerate(before_raw)]
                                    after = [{**seg, "id": next_id + len(before) + i} for i, seg in enumerate(after_raw)]
                                    job.update(status="running", leased_phase="chapter_extract", lease=uuid4().hex,
                                               dispatched=False, deadline=now + _LEASE_SECONDS)
                                    self.store._put(db, _JOB, key, job)
                                    return {"phase": "chapter_extract", "meeting_id": mid, "recipient_id": job["recipient_id"],
                                            "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                                            "before": before, "segments": segments, "after": after,
                                            "chapter_index": meta_chapter_index, "chapter_total": len(meta_ranges),
                                            "summary_hints": summary_hints,
                                            "verification_hints": verification_hints if meta_chapter_index == 0 else []}
                        else:
                            if not meta_chapter_drafts and not revisions:
                                job.update(direct_done=True, direct_results=[], direct_rejected=[])
                                self._publish_direct(db, project, key, job, meeting)
                                return None
                            cited_ids = {sid for draft in meta_chapter_drafts for sid in draft.get("segment_ids", ())}
                            prefix_len = len(mid) + 1
                            primary_pos = [i for i, r in enumerate(meta_rows) if r[0][prefix_len:] in cited_ids]
                            neighbor_pos = sorted({
                                j for i in primary_pos for j in range(max(0, i - 1), min(len(meta_rows), i + 2))
                            })
                            selected_indices = []
                            used = sum(len(r["text"]) for r in revisions)
                            for idx in [*primary_pos, *neighbor_pos]:
                                if idx in selected_indices:
                                    continue
                                length = int(meta_rows[idx][2] or 0)
                                if used + length <= DIRECT_MEETING_CHARS:
                                    selected_indices.append(idx)
                                    used += length
                            sorted_indices = sorted(selected_indices)
                            sel_ids = [meta_rows[i][0] for i in sorted_indices]
                            loaded = self._fetch_segments_by_ids(db, sel_ids)
                            if (
                                len(loaded) == len(sel_ids)
                                and all(
                                    loaded[k].get("segment_id") == sel_ids[k][prefix_len:]
                                    and not (
                                        loaded[k].get("source") == "file"
                                        and loaded[k].get("audio_start_ms") is not None
                                    )
                                    for k in range(len(loaded))
                                )
                            ):
                                if computed_meta_ranges or resliced_meta_ranges:
                                    job["chapter_ranges"] = meta_ranges
                                    job.setdefault("chapter_index", 0)
                                    job.setdefault("chapter_drafts", [])
                                segments = [{**seg, "id": n} for n, seg in enumerate(loaded, 1)]
                                segments.extend(self._manual_segment(revision, n) for n, revision in enumerate(
                                    revisions, len(segments) + 1))
                                job.update(status="running", leased_phase="chapter_reduce", lease=uuid4().hex,
                                           dispatched=False, deadline=now + _LEASE_SECONDS)
                                self.store._put(db, _JOB, key, job)
                                return {"phase": "chapter_reduce", "meeting_id": mid, "recipient_id": job["recipient_id"],
                                        "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                                        "before": [], "segments": segments, "after": [],
                                        "summary_hints": summary_hints, "verification_hints": verification_hints,
                                        "chapter_candidates": [d["draft"] for d in meta_chapter_drafts[:24]]}

        ordered = self._ordered_segments(db, mid)
        if not ordered and not revisions:
            if self._has_disputed_final(db, mid):
                self._record_quality_failure(db, key, job, "evidence_unavailable", phase="direct_extract")
                return None
            job.update(direct_done=True, direct_results=[], direct_rejected=[])
            self._publish_direct(db, project, key, job, meeting)
            return None
        if job.get("direct_done"):
            self._publish_direct(db, project, key, job, meeting)
            return None

        summary_hints, verification_hints = self._direct_hints(archive, use_archive)
        force_chapter = bool(job.get("force_chapter"))
        ordered_lengths = [len(s["text"]) for s in ordered]
        total_chars = sum(ordered_lengths) + sum(len(r["text"]) for r in revisions)
        if total_chars <= DIRECT_MEETING_CHARS and not force_chapter:
            segments = [{**segment, "id": n} for n, segment in enumerate(ordered, 1)]
            segments.extend(self._manual_segment(revision, n) for n, revision in enumerate(
                revisions, len(segments) + 1))
            job.update(status="running", leased_phase="direct_extract", lease=uuid4().hex,
                       dispatched=False, deadline=now + _LEASE_SECONDS)
            self.store._put(db, _JOB, key, job)
            return {"phase": "direct_extract", "meeting_id": mid, "recipient_id": job["recipient_id"],
                    "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                    "before": [], "segments": segments, "after": [],
                    "summary_hints": summary_hints, "verification_hints": verification_hints}

        # Long meeting (> DIRECT_MEETING_CHARS) or forced chapter fallback: sequential chapter Map-Reduce.
        ranges = job.get("chapter_ranges")
        chapter_index = job.get("chapter_index", 0)
        if not ranges:
            ranges = self._compute_chapter_ranges(
                ordered_lengths,
                force_chapter=force_chapter,
            )
            if force_chapter and len(ranges) < 2:
                self._record_quality_failure(db, key, job, "request_failed", phase="direct_extract")
                return None
            job["chapter_ranges"] = ranges
            job.setdefault("chapter_index", 0)
            job.setdefault("chapter_drafts", [])
        else:
            if force_chapter and len(ranges) < 2:
                self._record_quality_failure(db, key, job, "request_failed", phase="direct_extract")
                return None
            ranges, resliced = self._reslice_oversized_tail_ranges(
                ordered_lengths, ranges, chapter_index,
            )
            if resliced:
                job["chapter_ranges"] = ranges
        if chapter_index < len(ranges):
            start, end = ranges[chapter_index]
            chapter = ordered[start:end]
            before_raw = ordered[max(0, start - _LEARNING_CONTEXT_SEGMENTS):start]
            after_raw = ordered[end:end + _LEARNING_CONTEXT_SEGMENTS]
            segments = [{**seg, "id": n} for n, seg in enumerate(chapter, 1)]
            next_id = len(segments) + 1
            before = [{**seg, "id": next_id + i} for i, seg in enumerate(before_raw)]
            after = [{**seg, "id": next_id + len(before) + i} for i, seg in enumerate(after_raw)]
            job.update(status="running", leased_phase="chapter_extract", lease=uuid4().hex,
                       dispatched=False, deadline=now + _LEASE_SECONDS)
            self.store._put(db, _JOB, key, job)
            return {"phase": "chapter_extract", "meeting_id": mid, "recipient_id": job["recipient_id"],
                    "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                    "before": before, "segments": segments, "after": after,
                    "chapter_index": chapter_index, "chapter_total": len(ranges),
                    "summary_hints": summary_hints,
                    "verification_hints": verification_hints if chapter_index == 0 else []}

        # Final Reduce pass: assemble cited segments + neighbors + manual revisions within DIRECT_MEETING_CHARS.
        chapter_drafts = job.get("chapter_drafts", [])
        if not chapter_drafts and not revisions:
            job.update(direct_done=True, direct_results=[], direct_rejected=[])
            self._publish_direct(db, project, key, job, meeting)
            return None
        cited_ids = {sid for draft in chapter_drafts for sid in draft.get("segment_ids", ())}
        selected_indices = []
        used = sum(len(r["text"]) for r in revisions)
        primary_pos = [i for i, s in enumerate(ordered) if s["segment_id"] in cited_ids]
        neighbor_pos = sorted({j for i in primary_pos for j in range(max(0, i - 1), min(len(ordered), i + 2))})
        for idx in [*primary_pos, *neighbor_pos]:
            if idx in selected_indices:
                continue
            length = len(ordered[idx]["text"])
            if used + length <= DIRECT_MEETING_CHARS:
                selected_indices.append(idx)
                used += length
        segments = [{**ordered[i], "id": n} for n, i in enumerate(sorted(selected_indices), 1)]
        segments.extend(self._manual_segment(revision, n) for n, revision in enumerate(
            revisions, len(segments) + 1))
        job.update(status="running", leased_phase="chapter_reduce", lease=uuid4().hex,
                   dispatched=False, deadline=now + _LEASE_SECONDS)
        self.store._put(db, _JOB, key, job)
        return {"phase": "chapter_reduce", "meeting_id": mid, "recipient_id": job["recipient_id"],
                "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                "before": [], "segments": segments, "after": [],
                "summary_hints": summary_hints, "verification_hints": verification_hints,
                "chapter_candidates": [d["draft"] for d in chapter_drafts[:24]]}

    def _finish_direct(self, db, project, key, job, work, reviewed, collection_counts):
        sources = {segment["id"]: segment for segment in (*work["before"], *work["segments"], *work["after"])}
        meeting = self._meeting(db, project, work["meeting_id"])
        phase = work["phase"]
        if phase == "chapter_extract":
            drafts = job.setdefault("chapter_drafts", [])
            for entry, details, reason, _ in reviewed or ():
                if not entry:
                    continue
                used = [sources[q.id] for q in entry.sources if q.id in sources]
                seg_ids = sorted({part["segment_id"] for part in used if part.get("segment_id")})
                drafts.append({"draft": entry.model_dump(exclude={"sources"}), "segment_ids": seg_ids})
            job["chapter_index"] = job.get("chapter_index", 0) + 1
            job["processed"] = min(job["total"], job.get("processed", 0) + len(work["segments"]))
            paused = self._config(db, project).get("learning_paused")
            if paused:
                job["paused_by_user"] = True
            else:
                job.pop("paused_by_user", None)
            job.update(status="paused" if paused else "queued", lease="", dispatched=False)
            self.store._put(db, _JOB, key, job)
            return True

        accepted, rejected = [], []
        manual_refs = [{"anchor": segment["summary_anchor"], "revision": segment["revision"]}
                       for segment in sources.values() if segment.get("summary_anchor")]
        for entry, details, reason, _ in reviewed or ():
            if not entry:
                rejected.append(reason)
                continue
            refs, problem = self._learning_refs(entry, sources, meeting, allow_summary=True, direct_mode=True)
            if problem:
                rejected.append(problem)
                continue
            extras = []
            for text, quotes in details:
                if _canonical(text) in _canonical(entry.text):
                    continue
                detail = entry.model_copy(update={"text": text, "sources": quotes})
                detail_refs, detail_problem = self._learning_refs(
                    detail, sources, meeting, allow_summary=True, direct_mode=True)
                if not detail_problem:
                    extras.append({"text": text, "quotes": detail_refs})
            manual_versions = [{"anchor": segment["summary_anchor"], "revision": segment["revision"]}
                               for segment in sources.values() if segment.get("summary_anchor")
                               and any(_has(term, segment["text"]) for term in (entry.subject, entry.key, *entry.aliases))]
            accepted.append({
                "entry": entry.model_dump(), "refs": refs, "details": extras,
                "review_manual_refs": manual_refs, "manual_versions": manual_versions,
                "claim_evidence": [],
            })
        job["direct_done"] = True
        job["direct_results"] = accepted
        job["direct_rejected"] = rejected
        if collection_counts:
            job.setdefault("collection_counts", {})[phase] = dict(collection_counts)
        job["processed"] = job["total"]
        self._publish_direct(db, project, key, job, meeting)
        return True

    def _publish_direct(self, db, project, key, job, meeting):
        results = job.get("direct_results", [])
        rejected = job.get("direct_rejected", [])
        reviewed = {}
        for slot, result in enumerate(results):
            entry = LearnedMemory.model_validate(result["entry"])
            topics = sorted(self._review_topics(result["entry"]))
            reviewed[0, slot] = (entry, result, topics)

        conflicts = self._review_conflicts(db, meeting, reviewed)
        publication = Counter()
        seen, evidence_claims = set(), set()
        for index, (entry, result, _) in list(reviewed.items()):
            identity = (entry.kind, _canonical(entry.subject), _claim_text(entry.text),
                        _claim_text(entry.scope), entry.effective_on)
            claim = re.sub(r"^(?:会议已确认|会议确认|经会议确认)[：:，,]\s*", "", entry.text)
            evidence_identity = (
                entry.kind, _canonical(entry.subject), _canonical(entry.key), _claim_text(claim),
                _claim_text(entry.scope), entry.effective_on, entry.confidence, entry.change,
                frozenset((ref["segment_id"], ref.get("summary_anchor"), ref["revision"], ref["digest"])
                          for ref in result["refs"]),
                frozenset(detail["text"] for detail in result["details"]),
            )
            if index in conflicts:
                publication[conflicts[index]] += 1
                reviewed.pop(index)
            elif identity in seen or evidence_identity in evidence_claims:
                publication["duplicate_candidate"] += 1
                reviewed.pop(index)
            else:
                seen.add(identity)
                evidence_claims.add(evidence_identity)

        run = job["created_at"]
        cleared_ids = set()
        for entry in self._read_entries(db, project, self._seg_ref_entry_ids(db, project, meeting["id"])):
            if entry["origin"] != "learned" or entry["status"] != "active" or entry.get("only_meeting_selected"):
                continue
            retained = [group for group in entry["groups"] if not (
                group["meeting_id"] == meeting["id"] and group.get("learning_revision") == QUALITY_REVISION
                and not (entry["pinned"] and group.get("review_pipeline") != REVIEW_PIPELINE))]
            if len(retained) != len(entry["groups"]):
                updated = {**entry, "groups": retained}
                self.store._put(db, _ENTRY, _entry_key(project, entry["id"]), updated)
                self._sync_seg_ref(db, project, entry["id"], updated)
                cleared_ids.add(entry["id"])

        snapshot, published_at = self._snapshot(db, meeting), int(time.time())
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        for (_, slot), (entry, result, topics) in reviewed.items():
            disposition = self._remember(db, project, entry, result["refs"], meeting, job["grant_id"], True, quality={
                "snapshot": snapshot, "details": result["details"], "review_topics": topics,
                "review_pipeline": REVIEW_PIPELINE, "review_run": run, "review_candidate": f"direct:{slot}",
                "published_at": published_at,
                "archive_used": bool(job.get("archive_version")), "archive_version": job.get("archive_version", ""),
                "manual_versions": result["manual_versions"], "review_manual_refs": result["review_manual_refs"],
                "claim_evidence": []}, tombstones=tombstones)
            publication[disposition] += 1

        published = 0
        check_ids = cleared_ids | set(self._seg_ref_entry_ids(db, project, meeting["id"]))
        for entry in self._read_entries(db, project, check_ids):
            if entry.get("quality_only") and entry["origin"] == "learned" and not entry["groups"] and entry["status"] != "forgotten":
                self._delete(db, _ENTRY, _entry_key(project, entry["id"]))
                self._sync_seg_ref(db, project, entry["id"], None)
            elif any(group["meeting_id"] == meeting["id"] and group.get("review_run") == run
                     for group in entry["groups"]):
                published += 1

        job["review_diagnostics"] = {
            "mode": "chapter_map_reduce" if job.get("chapter_ranges") else "direct",
            "chapters": len(job.get("chapter_ranges") or ()),
            "accepted": len(results),
            "rejected": dict(Counter(rejected)),
            "request_counts": job.get("request_counts", {}),
            "collection": job.get("collection_counts", {}),
            "publication": dict(publication),
        }
        job.update(status="done", error=None, review_completed=published, review_pending=0,
                   lease="", dispatched=False)
        for field in ("direct_results", "direct_rejected", "chapter_drafts", "chapter_ranges",
                      "chapter_index", "direct_done"):
            job.pop(field, None)
        self._clear_drafts(job)
        self.store._put(db, _JOB, key, job)

    def _claim_summary(self, db, key, job, meeting, now, archive):
        # A source window is selected from the current transcript by the
        # minutes' versioned anchors. The minutes themselves are never evidence.
        hints = [*archive["summary_hints"], *archive["verification_hints"]]
        hints.sort(key=lambda hint: hint.get("section") != "decisions")
        unique = {}
        for hint in hints:
            refs = tuple(sorted({(ref["segment_id"], ref["revision"]) for ref in hint["source_refs"]}))
            unique.setdefault((hint["text"], refs), hint)
        hints = list(unique.values())
        cursor = job.get("summary_cursor", 0)
        selected, catalog = [], {}
        while cursor < len(hints) and len(selected) < 10:
            hint = hints[cursor]
            cursor += 1
            anchored = [segment for ref in hint["source_refs"] if
                        (segment := self._segment(db, meeting["id"], ref["segment_id"]))
                        and segment["revision"] == ref["revision"]]
            if not anchored:
                job["summary_without_current_anchor"] = job.get("summary_without_current_anchor", 0) + 1
                continue
            addition = {segment["segment_id"]: segment for segment in anchored}
            if sum(len(segment["text"]) for segment in (catalog | addition).values()) > _TOPIC_SCAN_CHARS:
                if selected:
                    cursor -= 1
                    break
                job["summary_context_over_limit"] = job.get("summary_context_over_limit", 0) + 1
                continue
            catalog.update(addition)
            selected.append((hint, anchored))
        if not selected:
            job["summary_cursor"] = cursor
            return None
        length = sum(len(segment["text"]) for segment in catalog.values())
        for _, anchored in selected:
            for anchor in anchored:
                for before in (True, False):
                    for context in self._discussion_context(db, meeting["id"], anchor, before=before, meeting=meeting):
                        segment_id = context["segment_id"]
                        if segment_id not in catalog and length + len(context["text"]) <= _TOPIC_SCAN_CHARS:
                            catalog[segment_id] = context
                            length += len(context["text"])
        ordered = sorted(catalog.values(), key=self._discussion_position)
        segments = [{**segment, "id": n} for n, segment in enumerate(ordered, 1)]
        segment_numbers = {segment["segment_id"]: segment["id"] for segment in segments}
        hint_items = []
        for hint, anchored in selected:
            current = {segment["segment_id"] for segment in anchored}
            source = {"archive_version": archive["version"]}
            if "anchor" in hint:
                source.update(kind="summary", anchor=hint["anchor"], section=hint["section"])
            else:
                source.update(kind="verification", question_id=hint["question_id"],
                              question_version=hint["question_version"])
            hint_items.append({"source": source, "text": hint["text"][:350], "evidence": [
                (segment_numbers[ref["segment_id"]], ref.get("quote", ""))
                for ref in hint["source_refs"] if ref["segment_id"] in current]})
        job.update(status="running", leased_phase="collect_summary", lease=uuid4().hex,
                   deadline=now + _LEASE_SECONDS, dispatched=False)
        self.store._put(db, _JOB, key, job)
        return {"phase": "collect_summary", "meeting_id": meeting["id"], "recipient_id": job["recipient_id"],
                "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                "before": [], "segments": segments, "after": [], "hint_items": hint_items,
                "summary_cursor": cursor}

    def _claim_review(self, db, project, key, job, meeting, now, revisions):
        cursor = job.get("manual_cursor", 0)
        if cursor < len(revisions):
            batch = revisions[cursor:cursor + 6]
            segments = [self._manual_segment(revision, n) for n, revision in enumerate(batch, 1)]
            job.update(status="running", leased_phase="collect_manual", lease=uuid4().hex,
                       dispatched=False, deadline=now + _LEASE_SECONDS)
            self.store._put(db, _JOB, key, job)
            return {"phase": "collect_manual", "meeting_id": meeting["id"], "recipient_id": job["recipient_id"],
                    "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                    "before": [], "segments": segments, "after": []}
        candidates = job.get("candidates", [])
        if not job.get("topics_grouped"):
            grouped = group_learning_topics(candidates, normalize=_canonical)
            ranked = sorted(enumerate(grouped),
                            key=lambda indexed: (-len(indexed[1]["origins"]),
                                                 -len(indexed[1]["evidence_anchors"]), indexed[0]))
            selected = {index for index, _ in ranked[:_MAX_REVIEW_TOPICS]}
            for i, topic in enumerate(grouped):
                if i not in selected:
                    topic.update(outcome="deferred", reason="review_limit")
            candidates = job["candidates"] = grouped
            job.update(topics_grouped=True, nomination_count=sum(len(topic["topic_hints"]) for topic in grouped))
        if not candidates and not job["total"] and self._has_disputed_final(db, meeting["id"]):
            self._record_quality_failure(db, key, job, "evidence_unavailable", phase="collect")
            return None
        index = job.get("review_index", 0)
        ordered = None
        review_index_cache = None
        while index < len(candidates):
            candidate = candidates[index]
            if candidate.get("outcome", "pending") != "pending":
                index += 1
                continue
            if ordered is None:
                ordered = self._ordered_segments(db, meeting["id"])
                review_index_cache = self._build_review_index(ordered)
            segments = self._review_segments(ordered, candidate, revisions, _precomputed=review_index_cache)
            if segments:
                job.update(status="running", leased_phase="review", lease=uuid4().hex, dispatched=False,
                           deadline=now + _LEASE_SECONDS, review_index=index)
                self.store._put(db, _JOB, key, job)
                return {"phase": "review", "meeting_id": meeting["id"], "recipient_id": job["recipient_id"],
                        "lease": job["lease"], "meeting_date": _today(meeting["created_at"]),
                        "before": [], "segments": segments, "after": [],
                        "candidate": {**candidate["draft"],
                                      "evidence_ids": self._review_evidence_ids(segments, candidate)},
                        "review_checkpoint": candidate.get("review_checkpoint"),
                        "topic_hints": [{k: v for k, v in hint.items() if k != "evidence_ids"}
                                        for hint in candidate["topic_hints"][:12]]}
            candidate.update(outcome="failed" if segments is None else "rejected",
                             reason="review_limit" if segments is None else "evidence_unavailable")
            index += 1
        self._publish_quality(db, project, key, job, meeting)
        return None

    @staticmethod
    def _review_evidence_ids(segments, candidate):
        # Number eligible spans in the same order as the review payload.
        anchors = {tuple(ref) for ref in candidate.get("evidence_anchors", [])}
        refs = []
        number = 0
        for segment in segments:
            for start, end in learning_spans(segment["text"]):
                if not LearningQuote.is_eligible(segment["text"][start:end]):
                    continue
                number += 1
                source_kind = "minutes" if segment.get("summary_anchor") else "transcript"
                source_id = segment.get("summary_anchor") or segment["segment_id"]
                if (source_kind, source_id, start, end) in anchors:
                    refs.append(number)
        return refs if candidate.get("topic_hints") else refs[:4]

    @staticmethod
    def _build_review_index(ordered):
        seg_id_to_idx = {}
        cue_indices = []
        total_chars = 0
        for i, segment in enumerate(ordered):
            seg_id_to_idx[segment["segment_id"]] = i
            text = segment["text"]
            total_chars += len(text)
            if _REVIEW_CUE_ANCHOR_RE.search(text) and _REVIEW_CUE_RE.search(text):
                cue_indices.append(i)
        return {
            "seg_id_to_idx": seg_id_to_idx,
            "cue_indices": cue_indices,
            "total_chars": total_chars,
        }

    @staticmethod
    def _compile_term_matcher(terms):
        folded_terms = []
        canon_terms = []
        for term in terms:
            t_fold = folded(term)
            if t_fold:
                t_fold_norm = folded(t_fold)
                ascii_re = (
                    re.compile(r"(?<![a-z0-9])" + re.escape(t_fold_norm) + r"(?![a-z0-9])")
                    if _ASCII_TERM_RE.fullmatch(t_fold_norm)
                    else None
                )
                folded_terms.append((t_fold, ascii_re))
            if not term.isascii() and not _HAS_NUM_OP_RE.search(term):
                c_term = _canonical(term)
                if len(c_term) >= 3:
                    canon_terms.append(c_term)
        if not folded_terms and not canon_terms:
            return lambda _text: False

        def matches(text):
            f_text = folded(text)
            for t_fold, ascii_re in folded_terms:
                if t_fold in f_text:
                    if ascii_re is None or ascii_re.search(f_text) is not None:
                        return True
            if canon_terms:
                c_text = "".join(ch for ch in f_text if ch.isalnum())
                for c_term in canon_terms:
                    if c_term in c_text:
                        return True
            return False

        return matches

    def _review_segments(self, ordered, candidate, revisions, *, _precomputed=None):
        terms = list(dict.fromkeys(term for draft in candidate.get("topic_hints", [candidate["draft"]])
                                  for term in (draft.get("subject", ""), draft.get("key", ""),
                                               *draft.get("aliases", [])) if term))
        matches_terms = self._compile_term_matcher(terms)
        direct = set(candidate["segment_ids"])
        if _precomputed is not None:
            seg_id_to_idx = _precomputed["seg_id_to_idx"]
            primary = {seg_id_to_idx[sid] for sid in direct if sid in seg_id_to_idx}
        else:
            primary = {i for i, segment in enumerate(ordered) if segment["segment_id"] in direct}
        # Include adjacent turns because they frequently contain a pronoun or a
        # correction. Keep a bounded local window so a generic subject cannot
        # pull the entire long meeting into one review request.
        first_evidence = min(primary, default=-1)
        manual_anchors = set(candidate.get("manual_anchors", ()))
        manual = [revision for revision in revisions
                  if revision["anchor"] in manual_anchors
                  or matches_terms(revision["text"])]

        direct_anchors = {(kind, source) for kind, source, *_ in candidate.get("evidence_anchors", [])}
        cited = {i for i in primary if ("transcript", ordered[i]["segment_id"]) in direct_anchors}
        selected_manual = [revision for revision in manual if ("minutes", revision["anchor"]) in direct_anchors]
        used = sum(len(revision["text"]) for revision in selected_manual)
        if used > REVIEW_INPUT_CHARS:
            return None

        n_ordered = len(ordered)

        def priority_indices():
            if primary:
                anchors = sorted(primary)
            else:
                # Summary-only candidates have no transcript segment IDs. Use
                # the first few matching turns as anchors instead of falling
                # back to the whole meeting.
                anchors = []
                for i, segment in enumerate(ordered):
                    if matches_terms(segment["text"]):
                        anchors.append(i)
                        if len(anchors) >= 3:
                            break
            focused = set()
            for anchor in anchors:
                focused.update(range(max(0, anchor - REVIEW_CONTEXT_RADIUS),
                                     min(n_ordered, anchor + REVIEW_CONTEXT_RADIUS + 1)))
            # Prefer turns close to the evidence, then a few late correction or
            # final-decision turns, then the tail as a last-resort tie-breaker.
            local_radius = REVIEW_CONTEXT_RADIUS * 3
            local_candidates = set()
            for anchor in anchors:
                local_candidates.update(range(max(0, anchor - local_radius),
                                              min(n_ordered, anchor + local_radius + 1)))
            local_terms = {i for i in local_candidates - focused if matches_terms(ordered[i]["text"])}
            if _precomputed is not None:
                all_cues = _precomputed["cue_indices"]
                start_pos = bisect.bisect_right(all_cues, first_evidence)
                cue_indices = all_cues[start_pos:]
            else:
                start_i = max(0, first_evidence + 1)
                cue_indices = [
                    i for i in range(start_i, n_ordered)
                    if _REVIEW_CUE_ANCHOR_RE.search(ordered[i]["text"])
                    and _REVIEW_CUE_RE.search(ordered[i]["text"])
                ]
            same_topic_cues = []
            other_cues = []
            for i in cue_indices:
                if matches_terms(ordered[i]["text"]):
                    same_topic_cues.append(i)
                else:
                    other_cues.append(i)
            tail = range(max(0, n_ordered - REVIEW_CONTEXT_RADIUS), n_ordered)
            return [*reversed(same_topic_cues[-REVIEW_MAX_FINAL_CUES:]), *sorted(cited, reverse=True), *sorted(primary),
                    *sorted(focused | local_terms),
                    *other_cues[-REVIEW_MAX_FINAL_CUES:], *tail]

        priorities = priority_indices()
        selected_indices = []
        selected_set = set()
        for index in priorities:
            if index in selected_set:
                continue
            length = len(ordered[index]["text"])
            if used + length <= REVIEW_INPUT_CHARS:
                selected_indices.append(index)
                selected_set.add(index)
                used += length
        if not cited.issubset(selected_set):
            # Losing a nominated source can hide a change of scope or a late
            # reversal from both the writer and the independent reviewer.
            return None
        if primary and not primary.intersection(selected_set) and not selected_manual:
            return None
        # Only use the whole sequence when it fits; the bounded path above is
        # intentionally local for long meetings.
        manual_chars = sum(len(r["text"]) for r in manual)
        if _precomputed is not None:
            ordered_chars = _precomputed["total_chars"]
            all_fit = ordered_chars + manual_chars <= REVIEW_INPUT_CHARS
        else:
            budget = REVIEW_INPUT_CHARS - manual_chars
            ordered_chars = 0
            all_fit = budget >= 0
            if all_fit:
                for segment in ordered:
                    ordered_chars += len(segment["text"])
                    if ordered_chars > budget:
                        all_fit = False
                        break
        if all_fit:
            selected_indices = list(range(n_ordered))
            used = ordered_chars + sum(len(r["text"]) for r in selected_manual)
        for revision in manual:
            if revision in selected_manual:
                continue
            length = len(revision["text"])
            if used + length <= REVIEW_INPUT_CHARS:
                selected_manual.append(revision)
                used += length
        result = [{**ordered[i], "id": n, "review_ordinal": i}
                  for n, i in enumerate(sorted(selected_indices), 1)]
        result.extend(self._manual_segment(revision, n) for n, revision in enumerate(
            selected_manual, len(result) + 1))
        return result

    @staticmethod
    def _review_topics(draft):
        key = _canonical(draft.get("key", ""))
        if not key:
            return set()
        names = {_canonical(word) for word in (draft.get("subject", ""), *draft.get("aliases", []))}
        return {_token(f"topic:{name}:{key}") for name in names if name}

    def _record_quality_failure(self, db, key, job, error, issues=(), *, phase=None, allow_chapter_fallback=False):
        phase = phase or job.get("leased_phase", "collect")
        if (
            phase == "direct_extract"
            and error == "request_failed"
            and allow_chapter_fallback
            and not job.get("direct_fallback_attempted")
            and job.get("total", 0) >= 2
        ):
            project = key.split(":", 1)[0]
            paused = bool(self._config(db, project).get("learning_paused"))
            job["direct_fallback_attempted"] = True
            job["force_chapter"] = True
            for field in ("chapter_ranges", "chapter_index", "chapter_drafts", "leased_phase", "collection_failure"):
                job.pop(field, None)
            if paused:
                job["paused_by_user"] = True
            else:
                job.pop("paused_by_user", None)
            job.update(status="paused" if paused else "queued", error=None,
                       lease="", dispatched=False, after=time.time())
            self.store._put(db, _JOB, key, job)
            return "paused" if paused else "queued"
        if phase in {"direct_extract", "chapter_extract", "chapter_reduce"}:
            job["collection_failure"] = {"phase": phase, "reason": error, "issues": list(issues)}
            job.update(status="failed", error=error, lease="", dispatched=False, review_pending=1)
            self.store._put(db, _JOB, key, job)
            return None
        if phase == "review":
            at = job["review_index"]
            job["candidates"][at].update(outcome="failed", reason=error,
                                         issues=list(issues))
            job["review_index"] = at + 1
        else:
            job["collection_failure"] = {"phase": phase, "reason": error, "issues": list(issues)}
        # The failed candidate remains parked, even when its HTTP outcome
        # is unknown. Other candidates have separate review requests.
        continue_review = phase == "review"
        job.update(status="queued" if continue_review else "failed", error=error, lease="", dispatched=False)
        if not continue_review:
            job["review_pending"] = self._pending_reviews(job)
        self.store._put(db, _JOB, key, job)

    @staticmethod
    def _pending_reviews(job):
        return sum(candidate.get("outcome", "pending") in {"pending", "failed", "deferred"}
                   for candidate in job.get("candidates", []))

    def _finish_quality(self, db, project, key, job, work, entries, reviewed, collection_counts, review_repair):
        if work.get("phase") in {"direct_extract", "chapter_extract", "chapter_reduce"}:
            return self._finish_direct(db, project, key, job, work, reviewed, collection_counts)
        sources = {segment["id"]: segment for segment in (*work["before"], *work["segments"], *work["after"])}
        meeting = self._meeting(db, project, work["meeting_id"])
        phase = work["phase"]
        if phase in {"collect", "collect_summary", "collect_manual"}:
            counts = Counter(collection_counts or {})
            drafts = job.setdefault("candidates", [])
            primary = {segment["id"] for segment in work["segments"]}
            for entry in entries or ():
                if not any(quote.id in primary or sources[quote.id].get("summary_anchor") for quote in entry.sources):
                    counts["context_only"] += 1
                    continue
                draft = entry.model_dump(exclude={"sources"})
                used = [sources[quote.id] for quote in entry.sources]
                evidence_anchors = [
                    ("minutes" if sources[quote.id].get("summary_anchor") else "transcript",
                     sources[quote.id].get("summary_anchor") or sources[quote.id]["segment_id"],
                     quote.offset, quote.offset + len(quote.quote))
                    for quote in entry.sources if quote.offset is not None
                ]
                candidate = {"draft": draft, "outcome": "pending", "origins": [phase],
                             "evidence_anchors": evidence_anchors,
                             "segment_ids": sorted({part["segment_id"] for part in used if part["segment_id"]}),
                             "manual_anchors": sorted({part["summary_anchor"] for part in used if part.get("summary_anchor")})}
                same = next((saved for saved in drafts if saved["draft"] == draft), None)
                if same:
                    prior_anchors = [tuple(ref) for ref in same.get("evidence_anchors", [])]
                    anchors = list(dict.fromkeys(prior_anchors + evidence_anchors))
                    same["evidence_anchors"] = anchors
                    for field in ("segment_ids", "manual_anchors", "origins"):
                        same[field] = sorted(set(same.get(field, [])) | set(candidate[field]))
                else:
                    drafts.append(candidate)
            by_phase = job.setdefault("collection_counts", {})
            by_phase[phase] = dict(Counter(by_phase.get(phase, {})) + counts)
            if len(drafts) > MAX_CANDIDATES:
                # Repeated leads about one topic are expected in long meetings.
                # Keep their source anchors while bounding stored wording variants.
                compacted = group_learning_topics(drafts, normalize=_canonical)
                for topic in compacted:
                    topic.pop("topic_hints", None)
                drafts[:] = compacted
            if len(drafts) > MAX_CANDIDATES:
                saved = self._read(db, _JOB, key)
                saved["review_diagnostics"] = {"nominations": len(drafts), "outcomes": {"collection_limit": 1},
                                               "collection": by_phase}
                self._record_quality_failure(db, key, saved, "collection_limit", phase=phase)
                return False
            if phase == "collect_summary":
                job["summary_cursor"] = work["summary_cursor"]
            elif phase == "collect_manual":
                job["manual_cursor"] = job.get("manual_cursor", 0) + len(primary)
            else:
                for segment in work["segments"]:
                    job.get("recheck", {}).pop(segment["segment_id"], None)
                if not work.get("rechecking"):
                    job.update(processed=job["processed"] + len(primary), cursor=work["segments"][-1]["event_seq"])
        else:
            index = job["review_index"]
            candidate = job["candidates"][index]
            if review_repair:
                repairs = job.setdefault("review_repair_counts", {})
                repairs[review_repair] = repairs.get(review_repair, 0) + 1
            results = []
            reasons = []
            for entry, details, reason, claims in reviewed or [(None, [], "review_rejected", [])]:
                if entry:
                    result, reason = self._review_result(entry, details, claims, sources, meeting)
                    if result:
                        results.append(result)
                reasons.append(reason)
            candidate.update(outcome="reviewed" if results else "rejected",
                             reason="evidence_confirmed" if results else reasons[0], reviewed=results,
                             entry_outcomes=reasons)
            candidate.pop("issues", None)
            candidate.pop("review_checkpoint", None)
            job["review_index"] = index + 1
        job.update(status="queued", lease="", dispatched=False)
        self.store._put(db, _JOB, key, job)
        return True

    def _review_result(self, entry, details, claims, sources, meeting):
        """Rebind reviewed evidence to its authoritative storage snapshot."""
        refs, problem = self._learning_refs(entry, sources, meeting, allow_summary=True,
                                            topic_verified=bool(claims))
        if problem:
            return None, problem
        evidence = "。".join(source.quote for source in entry.sources)
        manual = any(ref.get("summary_anchor") for ref in refs)
        if surface_conflict(entry.text, entry.scope, evidence, confirmed=entry.confidence == "explicit",
                            manual=manual, semantic_checked=bool(claims)):
            return None, "semantic_conflict"
        extras = []
        for text, quotes in details:
            if _canonical(text) in _canonical(entry.text):
                continue
            detail = entry.model_copy(update={"text": text, "sources": quotes})
            detail_refs, detail_problem = self._learning_refs(
                detail, sources, meeting, allow_summary=True, topic_verified=bool(claims))
            if not detail_problem and (claims or not surface_conflict(
                    text, entry.scope, "。".join(q.quote for q in quotes), confirmed=True,
                    manual=any(ref.get("summary_anchor") for ref in detail_refs))):
                extras.append({"text": text, "quotes": detail_refs})
        manual_refs = [{"anchor": segment["summary_anchor"], "revision": segment["revision"]}
                       for segment in sources.values() if segment.get("summary_anchor")]
        manual_versions = [{"anchor": segment["summary_anchor"], "revision": segment["revision"]}
                           for segment in sources.values() if segment.get("summary_anchor")
                           and any(_has(term, segment["text"]) for term in (entry.subject, entry.key, *entry.aliases))]
        return {"entry": entry.model_dump(), "refs": refs, "details": extras,
                "review_manual_refs": manual_refs, "manual_versions": manual_versions,
                "claim_evidence": self._bind_review_claims(meeting, sources, claims)}, "evidence_confirmed"

    @staticmethod
    def _bind_review_claims(meeting, sources, claims):
        if not claims:
            return []
        wanted = {number for claim in claims for field in ("evidence_ids", "contrary_evidence_ids")
                  for number in claim[field]}
        matched = {}
        number = 0
        for source in sources.values():
            for start, end in learning_spans(source["text"]):
                quote = source["text"][start:end]
                if not LearningQuote.is_eligible(quote):
                    continue
                number += 1
                if number in wanted:
                    matched[number] = BusinessMemory._learning_quote_reference(meeting, source, start, quote)
        return [{"role": claim["role"], "text": claim["text"],
                 "quotes": [matched[number] for number in claim["evidence_ids"]],
                 "contrary_quotes": [matched[number] for number in claim["contrary_evidence_ids"]]}
                for claim in claims]

    def _candidate_topics(self, candidate):
        return set().union(*(self._review_topics(draft) for draft in candidate.get("topic_hints", [candidate["draft"]])))

    def _publish_quality(self, db, project, key, job, meeting):
        candidates = job.get("candidates", [])
        failed = [candidate for candidate in candidates if candidate.get("outcome") in {"failed", "deferred"}]
        blocked_topics = set().union(*(self._candidate_topics(candidate) for candidate in failed))
        reviewed, completed_topics = {}, set()
        publication = Counter()
        for index, candidate in enumerate(candidates):
            topics = self._candidate_topics(candidate)
            if topics & blocked_topics:
                publication["blocked_by_incomplete_review"] += len(candidate.get("reviewed", []))
                continue
            completed_topics.update(topics)
            for slot, result in enumerate(candidate.get("reviewed", [])):
                result_topics = topics | self._review_topics(result["entry"])
                if result_topics & blocked_topics:
                    publication["blocked_by_incomplete_review"] += 1
                    continue
                entry = LearnedMemory.model_validate(result["entry"])
                reviewed[index, slot] = (entry, result, sorted(result_topics))

        conflicts = self._review_conflicts(db, meeting, reviewed)
        unresolved = []
        seen = set()
        evidence_claims = set()
        for index, (entry, result, _) in list(reviewed.items()):
            identity = (entry.kind, _canonical(entry.subject), _claim_text(entry.text),
                        _claim_text(entry.scope), entry.effective_on)
            # Only ignore boilerplate confirmation wording when the remaining
            # claim and all evidence agree. Similarity alone loses qualifiers.
            claim = re.sub(r"^(?:会议已确认|会议确认|经会议确认)[：:，,]\s*", "", entry.text)
            evidence_identity = (
                entry.kind, _canonical(entry.subject), _canonical(entry.key), _claim_text(claim),
                _claim_text(entry.scope), entry.effective_on, entry.confidence, entry.change,
                frozenset((ref["segment_id"], ref.get("summary_anchor"), ref["revision"], ref["digest"])
                          for ref in result["refs"]),
                frozenset(detail["text"] for detail in result["details"]),
            )
            if index in conflicts:
                publication[conflicts[index]] += 1
                candidates[index[0]]["reason"] = conflicts[index]
                if conflicts[index] == "unresolved_order_conflict":
                    candidates[index[0]]["outcome"] = "failed"
                    candidates[index[0]].pop("reviewed", None)
                    if candidates[index[0]] not in unresolved:
                        unresolved.append(candidates[index[0]])
                reviewed.pop(index)
            elif identity in seen or evidence_identity in evidence_claims:
                publication["duplicate_candidate"] += 1
                reviewed.pop(index)
            else:
                seen.add(identity)
                evidence_claims.add(evidence_identity)

        for index in list(reviewed):
            if candidates[index[0]]["outcome"] == "failed":
                reviewed.pop(index)
        retained_keys = {f"{index}:{slot}" for index, slot in reviewed}

        # Replace only the groups covered by a complete adjudication. Existing
        # groups of ambiguous provenance stay separate during partial review.
        run = job["created_at"]
        cleared_ids = set()
        for entry in self._read_entries(db, project, self._seg_ref_entry_ids(db, project, meeting["id"])):
            if entry["origin"] != "learned" or entry["status"] != "active" or entry.get("only_meeting_selected"):
                continue
            retained = [group for group in entry["groups"] if not (
                group["meeting_id"] == meeting["id"] and group.get("learning_revision") == QUALITY_REVISION
                and not (entry["pinned"] and group.get("review_pipeline") != REVIEW_PIPELINE)
                and not (group.get("review_run") == run and group.get("review_candidate") in retained_keys)
                and (not failed or set(group.get("review_topics", [])) & completed_topics
                     and not set(group["review_topics"]) & blocked_topics))]
            if len(retained) != len(entry["groups"]):
                updated = {**entry, "groups": retained}
                self.store._put(db, _ENTRY, _entry_key(project, entry["id"]), updated)
                self._sync_seg_ref(db, project, entry["id"], updated)
                cleared_ids.add(entry["id"])
        snapshot, published_at = self._snapshot(db, meeting), int(time.time())
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        for (index, slot), (entry, result, topics) in reviewed.items():
            disposition = self._remember(db, project, entry, result["refs"], meeting, job["grant_id"], True, quality={
                "snapshot": snapshot, "details": result["details"], "review_topics": topics,
                "review_pipeline": REVIEW_PIPELINE, "review_run": run, "review_candidate": f"{index}:{slot}",
                "published_at": published_at,
                "archive_used": bool(job.get("archive_version")), "archive_version": job.get("archive_version", ""),
                "manual_versions": result["manual_versions"], "review_manual_refs": result["review_manual_refs"],
                "claim_evidence": result.get("claim_evidence", [])}, tombstones=tombstones)
            publication[disposition] += 1
        published = 0
        check_ids = cleared_ids | set(self._seg_ref_entry_ids(db, project, meeting["id"]))
        for entry in self._read_entries(db, project, check_ids):
            if entry.get("quality_only") and entry["origin"] == "learned" and not entry["groups"] and entry["status"] != "forgotten":
                self._delete(db, _ENTRY, _entry_key(project, entry["id"]))
                self._sync_seg_ref(db, project, entry["id"], None)
            elif any(group["meeting_id"] == meeting["id"] and group.get("review_run") == run
                     for group in entry["groups"]):
                published += 1
        failed.extend(unresolved)
        pending = len(failed)
        job["review_diagnostics"] = {
            "nominations": job.get("nomination_count", len(candidates)),
            "topics": len(candidates),
            "topics_unreviewed": sum(candidate.get("outcome") == "deferred" for candidate in candidates),
            "nominations_by_kind": dict(Counter(draft["kind"] for candidate in candidates
                                               for draft in candidate["topic_hints"])),
            "origins": dict(Counter(origin for candidate in candidates for origin in candidate.get("origins", ()))),
            "outcomes": dict(Counter(candidate["reason"] for candidate in candidates if candidate.get("reason"))),
            "candidate_results": [
                {"kind": candidate["draft"]["kind"], "outcome": candidate.get("outcome", "pending"),
                 "reason": candidate.get("reason"), "entry_outcomes": candidate.get("entry_outcomes", [])}
                for candidate in candidates
            ],
            "attempts": sum(candidate.get("attempts", 0) for candidate in candidates),
            "request_counts": job.get("request_counts", {}),
            "collection": job.get("collection_counts", {}),
            "review_repairs": job.get("review_repair_counts", {}),
            "publication": dict(publication),
        }
        job.update(status="failed" if pending else "done", error=failed[0]["reason"] if failed else None,
                   review_completed=published, review_pending=pending, lease="", dispatched=False)
        if not pending:
            self._clear_drafts(job)
        self.store._put(db, _JOB, key, job)

    def _review_conflicts(self, db, meeting, reviewed):
        """An independently accepted quote can still be superseded in the same meeting."""
        conflicting = {}
        meeting_date = _today(meeting["created_at"])
        for index, (entry, result, _) in reviewed.items():
            for other_index, (other, other_result, _) in reviewed.items():
                if other_index >= index or entry.kind != other.kind or entry.kind not in {"rule", "decision"}:
                    continue
                if (_canonical(entry.subject), _claim_text(entry.scope), entry.effective_on or meeting_date) != (
                        _canonical(other.subject), _claim_text(other.scope), other.effective_on or meeting_date):
                    continue
                opposite_order = reversed_steps(entry.text, other.text)
                same_key = _canonical(entry.key) == _canonical(other.key)
                if not opposite_order and not (
                        same_key and "replace" in (entry.change, other.change)
                        and _same_equipment_count_claim(entry.text, other.text)):
                    continue
                if self._later_correction(db, meeting, entry, result, other, other_result, opposite_order):
                    conflicting[other_index] = "superseded_in_meeting"
                elif self._later_correction(db, meeting, other, other_result, entry, result, opposite_order):
                    conflicting[index] = "superseded_in_meeting"
                elif opposite_order:
                    conflicting.setdefault(index, "unresolved_order_conflict")
                    conflicting.setdefault(other_index, "unresolved_order_conflict")
        return conflicting

    def _later_correction(self, db, meeting, entry, newer, prior, older, opposite_order):
        if entry.confidence != "explicit" or not opposite_order and entry.change != "replace":
            return False

        def transcript_quotes(result):
            quotes = []
            for ref in result["refs"]:
                if ref.get("summary_anchor"):
                    continue
                segment = self._segment(db, meeting["id"], ref["segment_id"])
                if segment and segment["revision"] == ref["revision"]:
                    offset = ref["offset"]
                    quotes.append((self._discussion_position(segment), segment["text"][offset:offset + ref["length"]]))
            return quotes

        earlier = transcript_quotes(older)
        return (bool(earlier) and len(earlier) == len(older["refs"])
                and any(position > max(ordinal for ordinal, _ in earlier)
                        and (confirmed_order_correction(quote, prior.text) if opposite_order
                             else confirmed_replacement(quote))
                        for position, quote in transcript_quotes(newer)))

    @staticmethod
    def _discussion_position(segment):
        order = segment.get("audio_start_ms") if segment.get("source") == "file" else None
        if order is None:
            order = segment.get("transcript_order", segment["event_seq"])
        return order, segment["event_seq"]

    def _discussion_context(self, db, mid, anchor, *, before, meeting=None):
        anchor_order, anchor_seq = self._discussion_position(anchor)
        comparison, direction = ("<", "DESC") if before else (">", "ASC")
        if (
            anchor.get("source") != "file"
            and anchor_seq is not None
            and anchor_order == anchor_seq
            and self._can_use_seq_meta_order(db, mid, meeting)
        ):
            meta_ids = [
                row[0]
                for row in db.execute(
                    f"""SELECT id FROM wb_segment_meta
                        WHERE meeting_id=? AND id>? AND id<?
                          AND type='transcript.final' AND transcript_disputed=0
                          AND event_seq {comparison} ?
                        ORDER BY event_seq {direction}, id {direction} LIMIT ?""",
                    (mid, mid + ":", mid + ";", anchor_seq, _LEARNING_CONTEXT_SEGMENTS),
                )
            ]
            loaded = self._fetch_segments_by_ids(db, meta_ids)
            if (
                len(loaded) == len(meta_ids)
                and not any(
                    seg.get("source") == "file" and seg.get("audio_start_ms") is not None
                    for seg in loaded
                )
            ):
                return loaded
        order_sql = """coalesce(CASE WHEN json_extract(data,'$.source')='file'
                     THEN json_extract(data,'$.audio_start_ms') END,
                     json_extract(data,'$.transcript_order'), json_extract(data,'$.event_seq'))"""
        seq_sql = "json_extract(data,'$.event_seq')"
        rows = db.execute(f"""SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
            AND json_extract(data,'$.type')='transcript.final'
            AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)
            AND ({order_sql}, {seq_sql}) {comparison} (?, ?)
            ORDER BY {order_sql} {direction}, {seq_sql} {direction} LIMIT ?""",
            (mid + ":", mid + ";", anchor_order, anchor_seq, _LEARNING_CONTEXT_SEGMENTS))
        return [json.loads(row[0]) for row in rows]

    @staticmethod
    def _learning_context(segments, first_id):
        context, length = [], 0
        for segment in segments[:_LEARNING_CONTEXT_SEGMENTS]:
            length += len(segment["text"])
            if length > _LEARNING_CONTEXT_CHARS:
                break
            context.append({**segment, "id": first_id + len(context)})
        return context

    def _same_learning_basis(self, db, meeting, config, job):
        snapshot = (self._quality_snapshot(db, meeting, config) if job.get("learning_revision") == QUALITY_REVISION
                    else self._snapshot(db, meeting))
        return all(job.get(field) == value for field, value in snapshot.items())

    def _current_job(self, db, project, config, job):
        mid = job["meeting_id"]
        meeting = self._meeting(db, project, mid)
        source = self._read(db, _SOURCE, project + ":" + mid)
        if meeting and not job.get("explicit") and self._meeting_local_only_blocked(meeting):
            return False
        if (job["recipient_id"] != config["recipient_id"] or job["epoch"] != config["epoch"]
                or not self._source_allowed(source, config, meeting) or job.get("grant_id") != source["grant_id"]):
            return False
        if (job.get("learning_revision") == QUALITY_REVISION and not job.get("explicit")
                and config.get("learn_future") is False and source.get("automatic", True)):
            return False
        return self._same_learning_basis(db, meeting, config, job)

    def _check_work(self, db, actor, work, recipient_id):
        project = actor["project_id"]
        self.store._acl(db, actor, project, {"agent"})
        config = self._config(db, project)
        key = project + ":" + work["meeting_id"]
        job = self._read(db, _JOB, key)
        require(self._active(config, recipient_id) and job and job["status"] == "running"
                and job["lease"] == work["lease"] and job["deadline"] > time.time()
                and self._current_job(db, project, config, job), "本次学习已停止或依据已变更", 409)
        mid = work["meeting_id"]
        check_items = [item for item in (*work["before"], *work["segments"], *work["after"]) if not item.get("summary_anchor")]
        if check_items:
            wanted_keys = list(dict.fromkeys(f"{mid}:{item['segment_id']}" for item in check_items))
            seg_by_sid = {}
            for offset in range(0, len(wanted_keys), 200):
                chunk = wanted_keys[offset:offset + 200]
                placeholders = ",".join("?" for _ in chunk)
                for row_id, raw in db.execute(f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})", chunk):
                    seg = json.loads(raw)
                    if seg.get("type") == "transcript.final" and not seg.get("transcript_disputed"):
                        seg_by_sid[row_id[len(mid) + 1:]] = seg
            for item in check_items:
                segment = seg_by_sid.get(item["segment_id"])
                require(segment and segment["text"] == item["text"] and segment["revision"] == item["revision"]
                        and segment["event_seq"] == item["event_seq"], "学习依据已变更", 409)
        return project, key, job

    def check_work(self, actor, work, recipient_id, *, dispatch=False, correcting=False, request_timeout=None,
                   request_stage=None):
        requeued = False
        with self.store.transaction() as db:
            _, key, job = self._check_work(db, actor, work, recipient_id)
            blocked = self._learning_blocked(db)
            # The first response has arrived and the second request has yet
            # to reach the adapter. A transport failure does not take this path.
            unsent_correction = correcting and job.get("leased_phase") in {
                "collect", "collect_summary", "collect_manual", "review"}
            if blocked and (not job["dispatched"] or unsent_correction):
                job.update(status="queued", lease="", dispatched=False)
                self.store._put(db, _JOB, key, job)
                requeued = True
            if not blocked and dispatch:
                first_dispatch = not job["dispatched"]
                job["dispatched"] = True
                if request_timeout is not None:
                    job["deadline"] = time.time() + max(_LEASE_SECONDS, request_timeout + 30)
                if request_stage and job.get("review_pipeline") == REVIEW_PIPELINE:
                    repeated_stage = not first_dispatch and job.get("request_stage") == request_stage
                    stage = request_stage + ("_correction" if repeated_stage else "")
                    job["request_stage"] = request_stage
                    counts = job.setdefault("request_counts", {})
                    counts[stage] = counts.get(stage, 0) + 1
                if (first_dispatch and request_stage == "review" and job.get("review_pipeline") == REVIEW_PIPELINE
                        and job.get("candidates")):
                    candidate = job["candidates"][job["review_index"]]
                    candidate["attempts"] = candidate.get("attempts", 0) + 1
                self.store._put(db, _JOB, key, job)
        if requeued:
            raise LearningPaused("会议正在进行，会后学习已暂停", 409)
        require(not blocked, "会议正在进行，会后学习已暂停", 409)

    def save_review_checkpoint(self, actor, work, recipient_id, checkpoint):
        with self.store.transaction() as db:
            _, key, job = self._check_work(db, actor, work, recipient_id)
            require(job.get("leased_phase") == "review" and job["dispatched"], "复核结果无法保存", 409)
            job["candidates"][job["review_index"]]["review_checkpoint"] = checkpoint
            job["dispatched"] = False
            self.store._put(db, _JOB, key, job)

    def finish(self, actor, work, recipient_id, *, entries=None, error=None, reviewed=None, issues=(),
               collection_counts=None, review_repair=None, allow_chapter_fallback=False):
        notify_fallback = False
        try:
            with self.store.transaction() as db:
                key = actor["project_id"] + ":" + work["meeting_id"]
                try:
                    project, key, job = self._check_work(db, actor, work, recipient_id)
                except LiveError:
                    self.store._acl(db, actor, actor["project_id"], {"agent"})
                    current = self._read(db, _JOB, key)
                    if current and current["status"] == "running" and current["lease"] == work["lease"]:
                        project, mid = actor["project_id"], work["meeting_id"]
                        if current.get("learning_revision") == QUALITY_REVISION and error != "outcome_unknown":
                            config = self._config(db, project)
                            meeting = self._meeting(db, project, mid)
                            source = self._read(db, _SOURCE, key)
                            if current["dispatched"] and error is None and not current.get("scoped_retry"):
                                # We received a definitive result, but its original
                                # snapshot no longer matches. No unresolved handoff.
                                current["dispatched"] = False
                                self.store._put(db, _JOB, key, current)
                            self._cancel(db, project, mid, error="request_failed" if current["dispatched"] else None)
                            if (current["deadline"] > time.time() and self._active(config, recipient_id)
                                    and current["epoch"] == config["epoch"]
                                    and self._source_allowed(source, config, meeting)
                                    and source["grant_id"] == current["grant_id"]):
                                self._schedule(db, key, meeting, config, self._quality_snapshot(db, meeting, config),
                                               explicit=bool(current.get("explicit")))
                        else:
                            self._cancel(db, project, mid, error="outcome_unknown" if current.get("dispatched") else None)
                    return False
                if error:
                    code = error if error in _MODEL_ERROR else "request_failed"
                    fallback_state = None
                    if job.get("review_pipeline") == REVIEW_PIPELINE and (job["dispatched"] or work.get("review_checkpoint")):
                        fallback_state = self._record_quality_failure(
                            db, key, job, code, issues, allow_chapter_fallback=allow_chapter_fallback,
                        )
                    else:
                        self._cancel(db, project, work["meeting_id"], error=code)
                    notify_fallback = fallback_state == "queued"
                    return notify_fallback
                if not job["dispatched"]:
                    self._cancel(db, project, work["meeting_id"])
                    return False
                if job.get("learning_revision") == QUALITY_REVISION:
                    # Persist the definitive reply privately even if a call has
                    # just started. claim() will defer all dispatch and publication.
                    return self._finish_quality(db, project, key, job, work, entries, reviewed, collection_counts,
                                                review_repair)
                primary = {segment["id"] for segment in work["segments"]}
                sources = {segment["id"]: segment for segment in (*work["before"], *work["segments"], *work["after"])}
                meeting = self._meeting(db, project, work["meeting_id"])
                for entry in entries or ():
                    if not any(quote.id in primary for quote in entry.sources):
                        continue
                    refs, evidence_problem = self._learning_refs(entry, sources, meeting)
                    if refs:
                        dependencies = {item["segment_id"]: item["revision"] for item in sources.values()}
                        self._remember(db, project, entry, refs, meeting, job["grant_id"], not evidence_problem,
                                       dependencies=dependencies)
                for segment in work["segments"]:
                    job.get("recheck", {}).pop(segment["segment_id"], None)
                if not work.get("rechecking"):
                    job.update(processed=job["processed"] + len(primary), cursor=work["segments"][-1]["event_seq"])
                paused = self._config(db, project).get("learning_paused")
                done = job["processed"] >= job["total"] and not job.get("recheck")
                if not done and paused:
                    job["paused_by_user"] = True
                else:
                    job.pop("paused_by_user", None)
                job.update(lease="", dispatched=False, status="done" if done else "paused" if paused else "queued")
                self.store._put(db, _JOB, key, job)
                return True
        finally:
            if notify_fallback and hasattr(self.wb, "_notify_work"):
                self.wb._notify_work("learning")

    @staticmethod
    def _segment(db, mid, sid):
        value = BusinessMemory._read(db, "wb_segment", mid + ":" + sid)
        return value if value and value["type"] == "transcript.final" and not value.get("transcript_disputed") else None

    @staticmethod
    def _learning_quote_reference(meeting, segment, offset, quote):
        return {"meeting_id": meeting["id"], "segment_id": segment["segment_id"],
                **({"summary_anchor": segment["summary_anchor"]} if segment.get("summary_anchor") else {}),
                "revision": segment["revision"], "event_seq": segment["event_seq"],
                "offset": offset, "length": len(quote),
                "digest": _token(quote), "quote_key": _token(_canonical(quote)),
                "segment_key": _token(_canonical(segment["text"]))}

    @staticmethod
    def _learning_refs(entry, sources, meeting, *, allow_summary=False, topic_verified=False, direct_mode=False):
        if contains_credential_instruction(entry.text, entry.subject, entry.key, entry.scope, *entry.aliases,
                                           *(source.quote for source in entry.sources)):
            return [], "credential_instruction"
        if _UNRESOLVED_REFERENCE.search(entry.text):
            return [], "unresolved_reference"
        refs = []
        for source in entry.sources:
            segment = sources.get(source.id)
            if not segment or not LearningQuote.is_eligible(source.quote):
                return [], "quote_not_in_source"
            text = segment["text"]
            offset = text.find(source.quote) if source.offset is None else source.offset
            if offset < 0 or text[offset:offset + len(source.quote)] != source.quote:
                return [], "quote_not_in_source"
            if segment.get("summary_anchor") and not allow_summary:
                return [], "quote_not_in_source"
            refs.append(BusinessMemory._learning_quote_reference(meeting, segment, offset, source.quote))
        # Object and question labels can be established in nearby input lines.
        # Substantive figures in a proposed instruction must occur in its quotes.
        figures = set(re.findall(r"\d+(?:\.\d+)?", folded(entry.text)))
        quoted_text = " ".join(source.quote for source in entry.sources)
        if allow_summary and not topic_verified and not direct_mode and entry.scope and not _has(entry.scope, quoted_text):
            return [], "scope_not_in_quotes"
        if (allow_summary and not topic_verified and not direct_mode and entry.confidence == "explicit"
                and not any(ref.get("summary_anchor") for ref in refs)
                and missing_prerequisite(entry.text, entry.scope, quoted_text)):
            return [], "missing_prerequisite"
        if allow_summary and not direct_mode and not _has(entry.subject, quoted_text):
            return [], "subject_not_in_quotes"
        if direct_mode:
            if not figures.issubset(_extract_figures(quoted_text)):
                return [], "quantity_mismatch"
        elif not figures.issubset(re.findall(r"\d+(?:\.\d+)?", folded(quoted_text))):
            return [], "quantity_mismatch"
        if allow_summary and not _measured_quantities(entry.text).issubset(
                quantity for source in entry.sources for quantity in _measured_quantities(source.quote)):
            return [], "quantity_mismatch"
        # Keep counts tied to the specific equipment originally named. A bare
        # count from one arrangement cannot inherit a type from another.
        equipment = set(_TYPED_EQUIPMENT_COUNT.findall(folded(entry.text)))
        if equipment and not equipment.issubset(
                quantity for source in entry.sources for quantity in _TYPED_EQUIPMENT_COUNT.findall(folded(source.quote))):
            return [], "quantity_mismatch"
        if allow_summary:
            if not set(_EQUIPMENT_IDENTIFIER.findall(folded(entry.text))).issubset(
                    identifier for source in entry.sources for identifier in _EQUIPMENT_IDENTIFIER.findall(folded(source.quote))):
                return [], "quantity_mismatch"
            if not _model_counts(folded(entry.text)).issubset(
                    pair for source in entry.sources for pair in _model_counts(folded(source.quote))):
                return [], "quantity_mismatch"
        if direct_mode:
            if entry.subject.endswith("项目") and not _has(entry.subject, quoted_text):
                named = re.findall(r"[A-Za-z0-9\u3400-\u9fff_-]{2,24}?项目", quoted_text)
                if named and any(not _has(entry.subject, name) for name in named):
                    return [], "project_mismatch"
            joined_quotes = "。".join(source.quote for source in entry.sources)
            has_manual_anchor = any(ref.get("summary_anchor") for ref in refs)
            if not has_manual_anchor:
                if entry.confidence == "explicit" and missing_prerequisite(entry.text, entry.scope, joined_quotes):
                    return [], "missing_prerequisite"
                if direct_surface_conflict(
                    entry.text, entry.scope, joined_quotes,
                    confirmed=(entry.confidence == "explicit"),
                ):
                    return [], "semantic_conflict"
                if is_ephemeral_relative_todo(entry.kind, entry.text, entry.effective_on):
                    return [], "ephemeral_todo"
            elif current_order_conflict(entry.text, joined_quotes):
                return [], "semantic_conflict"
            comparisons = re.findall(r"([<>≤≥=]+)\s*(\d+(?:\.\d+)?)", _claim_text(entry.text))
            if comparisons:
                quoted_comparisons = _normalized_comparisons(quoted_text)
                if any((_RELATION_EQUIV.get(op, op), num) not in quoted_comparisons for op, num in comparisons):
                    return [], "quantity_mismatch"
            return list({(ref["segment_id"], ref.get("summary_anchor"), ref["offset"], ref["length"]): ref
                         for ref in refs}.values()), None
        batch_text = folded(" ".join(s["text"] for s in sources.values()))
        if not any(_has(term, batch_text) for term in [entry.subject, *entry.aliases]):
            return [], "subject_not_in_quotes"
        if topic_verified:
            if current_order_conflict(entry.text, "。".join(source.quote for source in entry.sources)):
                return [], "semantic_conflict"
            comparisons = re.findall(r"[<>≤≥=]+\s*\d+(?:\.\d+)?", _claim_text(entry.text))
            if any(comparison not in _claim_text(quoted_text) for comparison in comparisons):
                return [], "quantity_mismatch"
            return refs, None
        review_ordinals = [segment["review_ordinal"] for segment in sources.values() if "review_ordinal" in segment]
        after_transcript = max(review_ordinals, default=-1) + _LEARNING_CONTEXT_SEGMENTS + 1
        ordinals = {sid: segment.get("review_ordinal", after_transcript + index if review_ordinals else index)
                    for index, (sid, segment) in enumerate(sources.items())}
        positions = sorted({ordinals[source.id] for source in entry.sources})
        nearby = all(right - left <= _LEARNING_CONTEXT_SEGMENTS for left, right in zip(positions, positions[1:]))
        # A definition can be expanded across turns, but each distant quote
        # must independently name the exact term and contribute definition text.
        linked_definition = False
        if not nearby and allow_summary and entry.kind == "term" and entry.change == "new":
            term, subject = _canonical(entry.key), _canonical(entry.subject)
            definition_pairs = _pairs(_canonical(entry.text).replace(term, "").replace(subject, ""))
            linked_definition = (
                not any(ref.get("summary_anchor") for ref in refs)
                and not _NEGATED.search(folded(quoted_text))
                and all(_has(entry.key, source.quote) and _has(entry.subject, source.quote)
                        and not confirmed_replacement(source.quote)
                        and len(definition_pairs & _pairs(
                            _canonical(source.quote).replace(term, "").replace(subject, ""))) >= 2
                        for source in entry.sources)
            )
        if nearby or linked_definition:
            problem = BusinessMemory._claim_evidence_problem(entry, quoted_text, normalize_units=allow_summary)
        else:
            # Distant quotes must each support the whole claim.
            problem = ("distant_evidence" if any(
                BusinessMemory._claim_evidence_problem(entry, source.quote, normalize_units=allow_summary)
                for source in entry.sources) else None)
        return list({(ref["segment_id"], ref.get("summary_anchor"), ref["offset"], ref["length"]): ref
                     for ref in refs}.values()), problem

    @staticmethod
    def _claim_evidence_problem(entry, quote, *, normalize_units):
        if not _has(entry.subject, quote):
            return "subject_not_in_quotes"
        if entry.subject.endswith("项目"):
            named = re.findall(r"[A-Za-z0-9\u3400-\u9fff_-]{2,24}?项目", quote)
            if any(not _has(entry.subject, name) for name in named):
                return "project_mismatch"
        claim = _claim_text(entry.text)
        statement = _claim_text(quote)
        if bool(_NEGATED.search(claim)) != bool(_NEGATED.search(statement)):
            return "negation_mismatch"
        comparators = re.findall(r"[<>≤≥=]+\s*\d+(?:\.\d+)?", claim)
        if any(comparison not in statement for comparison in comparators):
            return "quantity_mismatch"
        if normalize_units:
            claim = _claim_text(_concentration_spellings(entry.text))
            statement = _claim_text(_concentration_spellings(quote))
        proposition = _canonical(claim).replace(_canonical(entry.subject), "").replace(_canonical(entry.key), "")
        pairs = _pairs(proposition)
        quote_pairs = _pairs(_canonical(statement))
        if len(pairs.intersection(quote_pairs)) < max(2, (len(pairs) * 2 + 4) // 5):
            return "claim_wording_mismatch"
        return None

    def _clear_v31_lookup_cache(self):
        with self._lookup_target_cache_lock:
            self._lookup_target_cache.clear()

    def _bump_memory(self, db, project):
        config = self._config(db, project)
        config["memory_revision"] = uuid4().hex
        self.store._put(db, _SETTINGS, project, config)
        self._clear_v31_lookup_cache()

    def _save_entry(self, db, project, entry):
        project_key = _entry_key(project, entry["id"])
        if entry["subject"] and entry["key"]:
            entry["family_digest"] = self._family(entry)
            entry["scope_digest"] = _token(_claim_text(entry["scope"]))
        self.store._put(db, _ENTRY, project_key, entry)
        self._sync_seg_ref(db, project, entry["id"], entry)
        db.execute("DELETE FROM wb_business_memory_terms WHERE project=? AND entry_id=?", (project, entry["id"]))
        if not entry.get("quality_only") and entry["status"] not in {"disabled", "forgotten", "unavailable"}:
            prefixes = _index_prefixes(entry)
            db.executemany("INSERT INTO wb_business_memory_terms VALUES (?,?,?)",
                           [(project, prefix, entry["id"]) for prefix in prefixes])
        self._bump_memory(db, project)

    def _revise(self, db, project, entry, **changes):
        entry.update(changes, version=entry["version"] + 1, updated_at=time.time())
        self._save_entry(db, project, entry)

    def _new_entry(self, db, project, item, **changes):
        now = time.time()
        entry = {**item, "id": uuid4().hex, "version": 1, "created_at": now, "updated_at": now,
                 "status": "active", "origin": "learned", "pinned": item.get("pinned", False), "groups": [],
                 "meeting_id": None, "superseded_on": None, "superseded_by": None, **changes}
        if entry["origin"] == "manual":
            entry["asserted_at"] = now
        self._save_entry(db, project, entry)
        return entry

    @staticmethod
    def _family(entry):
        return _token(":".join((entry["kind"], _canonical(entry["subject"]), _canonical(entry["key"]))))

    @staticmethod
    def _fingerprint(entry):
        return {
            "kind": entry["kind"],
            "subjects": sorted({_token(_canonical(word)) for word in (entry["subject"], *entry["aliases"])}),
            "key": _token(_canonical(entry["key"])),
            "scope": _token(_claim_text(entry["scope"])),
            "effective_on": entry["effective_on"],
            "claim_grams": sorted(_token(word) for word in _pairs(_canonical(entry["text"]), 3)),
        }

    def _prevent_relearning(self, tombstones, item, *, changed_scope=False, changed_date=False, meeting_id=None):
        if not tombstones:
            return False
        proposed = self._fingerprint(item)
        proposed_grams = set(proposed["claim_grams"])
        for forgotten in tombstones:
            if (item.get("id") == forgotten["entry_id"] and forgotten["allowed_meeting"]
                    and forgotten["allowed_meeting"] == meeting_id):
                continue
            if item.get("asserted_at", 0) > forgotten["created_at"]:
                continue
            if forgotten["kind"] != proposed["kind"] or not set(forgotten["subjects"]).intersection(proposed["subjects"]):
                continue
            overlap = set(forgotten["claim_grams"]) & proposed_grams
            related = len(overlap) >= 3 and len(overlap) / max(1, len(proposed_grams)) >= 0.48
            if forgotten["key"] != proposed["key"] and not related:
                continue
            if changed_scope and forgotten["scope"] != proposed["scope"]:
                continue
            if changed_date and proposed["effective_on"] > forgotten["effective_on"]:
                continue
            return True
        return False

    def _remember(self, db, project, learned, refs, meeting, grant_id, grounded, *, dependencies=None, quality=None,
                  tombstones=None):
        item = learned.model_dump(exclude={"sources", "confidence", "change"})
        meeting_date = _today(meeting["created_at"])
        item["effective_on"] = item["effective_on"] or meeting_date
        quotes = " ".join(source.quote for source in learned.sources)
        explicit = grounded and learned.confidence == "explicit" and (quality is not None or not re.search(
            r"可能|也许|猜测|假设|是不是|暂定|待确认|未定|\bperhaps|\bprobably|\bmaybe", folded(quotes)))
        exception = (learned.change == "exception" or _MEETING_SPECIFIC_SCOPE.match(folded(item["scope"])) is not None
                     or quality is not None and bool(re.search(
                         r"(?:仅限?|只限?|只用于)?(?:本|这|此)(?:次|轮|场|批)", folded(quotes))))
        replaces = explicit and not exception and learned.change == "replace" and bool(re.search(
            r"改为|改成|调整为|变更为|取代|替代|开始执行|不再|更换|生效|起执行|以后|从今|下月|明年|\breplac|\bchang|\beffective",
            folded(quotes)))
        if item["effective_on"] != meeting_date and (not replaces or not _date_stated(item["effective_on"], meeting_date, quotes)):
            return "effective_date_not_supported"
        if item["scope"] and not _has(item["scope"], quotes) and (quality or {}).get("review_pipeline") != REVIEW_PIPELINE:
            # An independently checked scope may collapse a spoken repeated
            # conjunction in its own cited passage.
            scope_quotes = (ref for claim in (quality or {}).get("claim_evidence", ())
                            if claim["role"] == "scope" and _has(item["scope"], claim["text"])
                            for ref in claim["quotes"])
            if not any(_has(item["scope"], re.sub(r"([和与及])\1+", r"\1", original["quote"]))
                       for ref in scope_quotes if (original := self._quote(db, meeting, ref))):
                return "scope_not_in_quotes"
        item["aliases"] = [alias for alias in item["aliases"] if _has(alias, quotes)]
        dated_change = replaces and learned.effective_on is not None and (
            item["effective_on"] != meeting_date or bool(re.search(r"今起|今天起|即日起|effective immediately",
                                                                  folded(quotes))))
        forgotten_rows = self._project_rows(db, _FORGOTTEN, project) if tombstones is None else tombstones
        if self._prevent_relearning(forgotten_rows, item,
                                    changed_scope=explicit and bool(item["scope"]), changed_date=dated_change):
            return "forgotten_memory"
        scoped_meeting = meeting["id"] if exception else None
        group = {"meeting_id": meeting["id"], "explicit": explicit, "quotes": refs,
                 "meeting_date": meeting_date, "meeting_at": meeting.get("ended_at") or meeting["created_at"],
                 "aliases": item["aliases"], "effective_on": item["effective_on"], "dated_change": dated_change,
                 "grant_id": grant_id, "grounded": grounded,
                 "learning_revision": QUALITY_REVISION if quality is not None else _LEARNING_REVISION,
                 "dependencies": dependencies or {}}
        if quality is not None:
            group.update(quality)
        if grounded and group.get("review_pipeline") == REVIEW_PIPELINE:
            # This particular group reviewed the whole proposed rule, not just its aliases.
            group["artifact_claim"] = self._artifact_claim(item)
        family_digest = self._family(item)
        scope_digest = _token(_claim_text(item["scope"]))
        siblings = [row for row in self._family_entries(db, project, family_digest, scope_digest)
                    if row["status"] != "forgotten" and row["meeting_id"] == scoped_meeting]
        if quality is not None:
            return self._remember_reviewed(db, project, item, group, siblings, scoped_meeting)
        siblings = [entry for entry in siblings if not entry.get("quality_only")]
        last_evidence = max(ref["event_seq"] for ref in refs)
        for sibling in siblings:
            if sibling["origin"] != "learned" or _claim_text(sibling["text"]) == _claim_text(item["text"]):
                continue
            for saved in sibling["groups"]:
                if (saved["meeting_id"] == meeting["id"] and saved.get("replacement_utterance")
                        and saved["effective_on"] == item["effective_on"]
                        and min(ref["event_seq"] for ref in saved["quotes"]) > last_evidence):
                    return  # This discussion already contains a later explicit correction.
        if replaces:
            group["replacement_utterance"] = True
            for sibling in siblings:
                if sibling["pinned"] or sibling["origin"] != "learned" or sibling["status"] != "active":
                    continue
                if _claim_text(sibling["text"]) == _claim_text(item["text"]):
                    continue
                first_evidence = min(ref["event_seq"] for ref in refs)
                older = [saved for saved in sibling["groups"] if saved["meeting_id"] == meeting["id"]
                         and saved["effective_on"] == item["effective_on"]
                         and max(ref["event_seq"] for ref in saved["quotes"]) < first_evidence]
                if older and len(older) == len(sibling["groups"]):
                    # Keep the old evidence as history. Same-source correction
                    # must not overwrite a separately corroborated conclusion.
                    self._revise(db, project, sibling, superseded_on=item["effective_on"])
        for entry in siblings:
            same_meeting = [saved for saved in entry["groups"] if saved["meeting_id"] == meeting["id"]]
            if same_meeting and (entry["origin"] == "corrected" or entry["status"] == "disabled"):
                return
            if entry["origin"] != "learned" or entry["status"] == "disabled" or _claim_text(entry["text"]) != _claim_text(item["text"]):
                continue
            # A later explicit replacement of an expired version is a new interval.
            if entry["superseded_on"] and item["effective_on"] >= entry["superseded_on"]:
                if replaces:
                    continue
                return
            # A late older source can't rewrite the start date of an explicit replacement.
            if item["effective_on"] < entry["effective_on"] and entry.get("replacement"):
                continue
            if any(saved["grant_id"] == grant_id and saved.get("learning_revision") == _LEARNING_REVISION
                   for saved in same_meeting):
                return
            quality_groups = [saved for saved in entry["groups"] if saved.get("learning_revision") == QUALITY_REVISION]
            other_groups = [saved for saved in entry["groups"] if saved["meeting_id"] != meeting["id"]
                            and saved.get("learning_revision") != QUALITY_REVISION]
            recording = meeting.get("audio_import", {}).get("audio_digest")
            known_recordings = [self._meeting(db, project, saved["meeting_id"]) for saved in other_groups]
            potentially_duplicate = [saved for saved, source in zip(other_groups, known_recordings)
                                     if not recording or not source or not source.get("audio_import", {}).get("audio_digest")]
            if any({quote[field] for saved in potentially_duplicate for quote in saved["quotes"]}
                   .intersection(quote[field] for quote in refs) for field in ("quote_key", "segment_key")):
                return
            groups = [*other_groups, group]
            self._revise(db, project, entry, groups=[*groups, *quality_groups],
                         aliases=list(dict.fromkeys(alias for group in groups for alias in group["aliases"]))[:6],
                         effective_on=min(group["effective_on"] for group in groups))
            return
        later = [row for row in siblings if row.get("replacement") and row["effective_on"] > item["effective_on"]]
        successor = min(later, key=lambda row: row["effective_on"]) if later else None
        entry = self._new_entry(db, project, item, groups=[group], meeting_id=scoped_meeting,
                                replacement=replaces, superseded_on=successor["effective_on"] if successor else None,
                                superseded_by=successor["id"] if successor else None)
        if replaces:
            for sibling in siblings:
                if (sibling["pinned"] or sibling["origin"] != "learned"
                        or sibling["effective_on"] >= entry["effective_on"]
                        or max((source["meeting_date"] for source in sibling["groups"]), default="") > meeting_date
                        or sibling["superseded_on"] and sibling["superseded_on"] <= entry["effective_on"]):
                    continue
                self._revise(db, project, sibling, superseded_on=entry["effective_on"], superseded_by=entry["id"])

    def _remember_reviewed(self, db, project, item, group, siblings, scoped_meeting):
        mid = group["meeting_id"]
        for entry in self._read_entries(db, project, self._seg_ref_entry_ids(db, project, mid)):
            if entry["origin"] != "corrected" and entry["status"] != "disabled":
                continue
            if (any(saved["meeting_id"] == mid for saved in entry["groups"]) and
                    entry["kind"] == item["kind"] and _has(entry["subject"], item["subject"])):
                return "owner_override"
        for entry in siblings:
            if (entry["origin"] != "learned" or entry["status"] != "active"
                    or _claim_text(entry["text"]) != _claim_text(item["text"])):
                continue
            if any(saved["meeting_id"] == mid and saved.get("review_pipeline") == REVIEW_PIPELINE
                   for saved in entry["groups"]):
                return "duplicate_existing"
            # Keep the ID and pin of identical older memories, without changing
            # the version or data that existing live consumers have approved.
            updated = {**entry, "groups": [*entry["groups"], group]}
            self.store._put(db, _ENTRY, _entry_key(project, entry["id"]), updated)
            self._sync_seg_ref(db, project, entry["id"], updated)
            return "merged"
        self._new_entry(db, project, item, groups=[group], meeting_id=scoped_meeting, quality_only=True)
        return "written"

    def _strip_source(self, db, project, meeting_id, *, segment_id=None, segment_ids=None,
                      summary_revisions=(), archive_only=False, entries=None):
        affected = segment_ids if segment_ids is not None else ({segment_id} if segment_id else None)
        if entries is None:
            if affected is not None and not archive_only and not summary_revisions:
                entry_ids = self._seg_ref_entry_ids(db, project, meeting_id, affected)
            else:
                entry_ids = self._seg_ref_entry_ids(db, project, meeting_id)
            if not entry_ids:
                return
            entries = self._read_entries(db, project, entry_ids)
        if not entries:
            return
        secure_enabled = False

        def ensure_secure_write():
            nonlocal secure_enabled
            if not secure_enabled:
                with self._view_cache_lock:
                    self._view_cache.clear()
                db.execute("PRAGMA secure_delete=ON")
                secure_enabled = True

        def invalidated(group):
            if group["meeting_id"] != meeting_id:
                return False
            if archive_only:
                return group.get("archive_used", False)
            claim_refs = [ref for claim in group.get("claim_evidence", ())
                          for ref in (*claim["quotes"], *claim["contrary_quotes"])]
            if summary_revisions:
                refs = [*group.get("review_manual_refs", ()), *group.get("manual_versions", ()),
                        *group["quotes"], *claim_refs,
                        *(quote for detail in group.get("details", ()) for quote in detail["quotes"])]
                return any((ref.get("summary_anchor") or ref.get("anchor"), ref["revision"]) in summary_revisions
                           for ref in refs)
            return (affected is None or any(ref["segment_id"] in affected for ref in (*group["quotes"], *claim_refs))
                    or any(sid in affected for sid in group.get("dependencies", {})))

        for entry in entries:
            groups = [group for group in entry["groups"] if not invalidated(group)]
            if len(groups) == len(entry["groups"]):
                if affected is None and not archive_only and not summary_revisions and entry["meeting_id"] == meeting_id:
                    ensure_secure_write()
                    self._delete(db, _ENTRY, _entry_key(project, entry["id"]))
                    self._sync_seg_ref(db, project, entry["id"], None)
                    db.execute("DELETE FROM wb_business_memory_terms WHERE project=? AND entry_id=?",
                               (project, entry["id"]))
                    self._bump_memory(db, project)
                continue
            ensure_secure_write()
            if not groups or entry["origin"] == "corrected":
                groups = []
                entry.update(text="", aliases=[], subject="", key="", scope="", status="unavailable")
            else:
                entry["artifact_reduced"] = True
                entry["aliases"] = list(dict.fromkeys(alias for group in groups for alias in group["aliases"]))[:6]
                entry["effective_on"] = min(group["effective_on"] for group in groups)
            self._revise(db, project, entry, groups=groups)

    def forget_meeting(self, db, meeting_id, project_id):
        self._revoke_artifact_sources(db, _entry_key(project_id, meeting_id), erase=True)
        self._strip_source(db, project_id, meeting_id)
        self._purge_v31_meeting(db, project_id, meeting_id, delete_job=True)
        self._delete(db, _SOURCE, _entry_key(project_id, meeting_id))
        self._delete(db, _JOB, _entry_key(project_id, meeting_id))
        self._clear_v31_lookup_cache()

    def invalidate_source(self, db, meeting, *, segment_id=None):
        project, mid = meeting["project_id"], meeting["id"]
        key = _entry_key(project, mid)
        source = self._read(db, _SOURCE, key)
        if not source or source.get("excluded") or source.get("reopen_id"):
            return
        if segment_id is None and source["permission"] != self._permission(meeting):
            # Ambiguous change in authority: keep the owner's local card for
            # inspection, freeze its disclosure. Raw-source paths still require
            # their original exact permission and cannot use this receipt.
            self._revoke_artifact_sources(db, key)
            self._invalidate_project_issue_caches(db, project)
        else:
            self._strip_source(db, project, mid, segment_id=segment_id)
            self._invalidate_v31_segments(db, meeting, {segment_id: None} if segment_id else None)
        if segment_id is None:
            self._cancel(db, project, mid)
            self._cancel_fact_job(db, project, mid)
        if source["permission"] == self._permission(meeting):
            self.schedule(db, meeting)

    def invalidate_segments(self, db, meeting, revisions):
        project, mid = meeting["project_id"], meeting["id"]
        source = self._read(db, _SOURCE, _entry_key(project, mid))
        if source and not (source.get("excluded") or source.get("reopen_id")):
            entry_ids = self._seg_ref_entry_ids(db, project, mid, revisions.keys())
            v10_ids = [eid for eid in entry_ids if not eid.startswith("v11:")]
            v11_ids = [eid[4:] for eid in entry_ids if eid.startswith("v11:")]
            if v10_ids:
                affected_entries = self._read_entries(db, project, v10_ids)
                dependent = {sid for entry in affected_entries for group in entry["groups"] if group["meeting_id"] == mid
                             and (any(ref["segment_id"] in revisions for ref in group["quotes"])
                                  or any(sid in revisions for sid in group.get("dependencies", {})))
                             for sid in (*group.get("dependencies", {}), *(ref["segment_id"] for ref in group["quotes"]))}
                self._strip_source(db, project, mid, segment_ids=revisions, entries=affected_entries)
            else:
                dependent = set()
            if v11_ids:
                self._invalidate_v31_segments(db, meeting, revisions, fact_ids=v11_ids)
            invalidated = {(item["anchor"], item["revision"]) for item in self.wb._summary_revisions(db, mid)
                           if not item.get("withdrawn") and any(
                               revisions.get(ref["segment_id"]) == ref["revision"] for ref in item["source_refs"])}
            if invalidated:
                self.refresh_learning_sources(db, meeting, invalidated_revisions=invalidated)
            for sid in dependent - revisions.keys():
                if segment := self._segment(db, mid, sid):
                    meeting.setdefault("memory_recheck", {})[sid] = segment["revision"]
            self.schedule(db, meeting)

    def _summary_revisions_cached(self, db, mid, memo=None):
        if memo is not None and "summary_revisions" in memo:
            cache = memo["summary_revisions"]
            if mid not in cache:
                cache[mid] = self.wb._summary_revisions(db, mid)
            return cache[mid]
        return self.wb._summary_revisions(db, mid)

    def _summary_revision_source_cached(self, db, meeting, anchor, revision, memo=None):
        if memo is not None and "summary_sources" in memo:
            cache = memo["summary_sources"]
            key = (meeting["id"], anchor, revision)
            if key not in cache:
                cache[key] = self.wb.summary_revision_source(db, meeting, anchor, revision)
            return cache[key]
        return self.wb.summary_revision_source(db, meeting, anchor, revision)

    def _quote(self, db, meeting, ref, *, seg_cache=None, memo=None):
        if anchor := ref.get("summary_anchor"):
            revision = self._summary_revision_source_cached(db, meeting, anchor, ref["revision"], memo=memo)
            if not revision:
                return None
            quote = revision["text"][ref["offset"]:ref["offset"] + ref["length"]]
            if _token(quote) != ref["digest"]:
                return None
            return {"meeting_id": meeting["id"], "title": meeting["title"], "summary_anchor": anchor,
                    "revision": ref["revision"], "quote": quote}
        if seg_cache is not None:
            key = (meeting["id"], ref["segment_id"])
            if key not in seg_cache:
                seg_cache[key] = self._segment(db, meeting["id"], ref["segment_id"])
            segment = seg_cache[key]
        else:
            segment = self._segment(db, meeting["id"], ref["segment_id"])
        if (not segment or segment.get("transcript_disputed")
                or segment["revision"] != ref["revision"] or segment["event_seq"] != ref["event_seq"]):
            return None
        quote = segment["text"][ref["offset"]:ref["offset"] + ref["length"]]
        if _token(quote) != ref["digest"]:
            return None
        return {"meeting_id": meeting["id"], "title": meeting["title"], "segment_id": ref["segment_id"],
                "revision": ref["revision"], "event_seq": ref["event_seq"], "quote": quote,
                "occurred_at": segment.get("occurred_at"), "audio_start_ms": segment.get("audio_start_ms")}

    def _relevant_manual_versions(self, db, meeting, entry, group, *, memo=None):
        terms = (entry["subject"], entry["key"], *group["aliases"])
        return [{"anchor": item["anchor"], "revision": item["revision"]}
                for item in self._summary_revisions_cached(db, meeting["id"], memo=memo)
                if not item.get("withdrawn") and any(_has(term, item["text"]) for term in terms)
                and self._summary_revision_source_cached(db, meeting, item["anchor"], item["revision"], memo=memo)]

    def _valid_groups(self, db, project, entry, config, *, before=None, include_legacy=False, local_preview=False,
                      quality_view=False, memo=None, artifact=False):
        if entry.get("quality_only") and entry["origin"] == "learned" and not (include_legacy or quality_view):
            return []
        if entry["origin"] == "learned" and contains_credential_instruction(
                entry["text"], entry["subject"], entry["key"], entry["scope"], *entry["aliases"]):
            return []
        meetings_cache = memo.get("meetings") if memo else None
        meetings_complete = bool(memo and memo.get("meetings_complete"))
        sources_cache = memo.get("sources") if memo else None
        sources_complete = bool(memo and memo.get("sources_complete"))
        snapshots_cache = memo.get("snapshots") if memo else None
        seg_cache = memo.get("segments") if memo else None
        result = []
        for group in (entry.get("groups") if isinstance(entry.get("groups"), list) else ()):
            if not isinstance(group, dict) or not isinstance(group.get("meeting_id"), str) or not isinstance(group.get("quotes"), list):
                continue
            quality = group.get("learning_revision") == QUALITY_REVISION
            if not include_legacy:
                if quality and not quality_view:
                    continue
                if quality_view and entry["origin"] == "learned" and not quality:
                    continue
                if (quality and entry["origin"] == "learned" and not entry["pinned"]
                        and group.get("review_pipeline") != REVIEW_PIPELINE):
                    continue
            if (not quality and not include_legacy and entry["origin"] == "learned" and not entry["pinned"]
                    and group.get("learning_revision") != _LEARNING_REVISION
                    and not (local_preview and group.get("learning_revision") == 2)):
                continue
            mid = group["meeting_id"]
            if before is not None and group["meeting_at"] > before:
                continue
            if meetings_cache is not None:
                if mid in meetings_cache:
                    meeting = meetings_cache[mid]
                elif meetings_complete:
                    meeting = None
                else:
                    meeting = self._meeting(db, project, mid)
                    meetings_cache[mid] = meeting
            else:
                meeting = self._meeting(db, project, mid)
            if artifact:
                source = self._artifact_source(db, project, meeting, group, memo=memo)
                if not source:
                    continue
                dep_invalid = False
                for sid, rev in group.get("dependencies", {}).items():
                    if sid.startswith("summary:"):
                        continue
                    if seg_cache is not None:
                        skey = (mid, sid)
                        if skey not in seg_cache:
                            seg_cache[skey] = self._segment(db, mid, sid)
                        segment = seg_cache[skey]
                    else:
                        segment = self._segment(db, mid, sid)
                    if not segment or segment["revision"] != rev:
                        dep_invalid = True
                        break
                if dep_invalid:
                    continue
            else:
                if sources_cache is not None:
                    if mid in sources_cache:
                        source = sources_cache[mid]
                    elif sources_complete:
                        source = None
                    else:
                        source = self._read(db, _SOURCE, _entry_key(project, mid))
                        sources_cache[mid] = source
                else:
                    source = self._read(db, _SOURCE, _entry_key(project, mid))
                if not self._source_allowed(source, config, meeting) or group["grant_id"] != source["grant_id"]:
                    continue
            if (group.get("learning_revision") == 2 and not group.get("dependencies")
                    and meeting.get("transcript_revision_epoch")):
                # Older extraction did not record unquoted context dependencies.
                continue
            if quality:
                if snapshots_cache is not None:
                    if mid not in snapshots_cache:
                        snapshots_cache[mid] = self._snapshot(db, meeting)
                    snap = snapshots_cache[mid]
                else:
                    snap = self._snapshot(db, meeting)
                if (group.get("snapshot") != snap
                        or group.get("archive_used") and (source.get("allow_archive_sources") is not True
                            or "archive_version" in group and group["archive_version"] != source.get("archive_version"))
                        or any(not self._summary_revision_source_cached(db, meeting, ref["anchor"], ref["revision"], memo=memo)
                               for ref in group.get("review_manual_refs", ()))
                        or (entry["origin"] == "learned" and source.get("allow_archive_sources") is True
                            and group.get("manual_versions", []) != self._relevant_manual_versions(db, meeting, entry, group, memo=memo))):
                    continue
            quotes = [self._quote(db, meeting, ref, seg_cache=seg_cache, memo=memo) for ref in group["quotes"]]
            if all(quotes) and (entry["origin"] != "learned" or
                                not contains_credential_instruction(*(quote["quote"] for quote in quotes))):
                recording = meeting.get("audio_import", {}).get("audio_digest")
                result.append(({**group, "recording": recording} if recording else group, quotes))
        return result

    @staticmethod
    def _independent_sources(groups):
        return len({group.get("recording") or group["meeting_id"] for group, _ in groups if group["grounded"]})

    @staticmethod
    def _qualified(entry, groups):
        if entry["origin"] == "corrected":
            return bool(entry["text"] and groups and len(groups) == len(entry["groups"]))
        return bool(entry["text"] and (entry["origin"] == "manual"
                    or any(group["explicit"] for group, _ in groups) or BusinessMemory._independent_sources(groups) >= 2))

    @staticmethod
    def _qualified_for_detection(entry, groups):
        if entry["origin"] == "manual":
            return bool(entry["pinned"] and (entry["meeting_id"] or entry["scope"]))
        if entry["origin"] == "corrected":
            return False
        return BusinessMemory._independent_sources(groups) >= 2 and any(group["explicit"] for group, _ in groups)

    def _may_use(self, entry, groups, meeting_id, tombstones):
        return self._qualified(entry, groups) and self._whole_artifact_supported(entry, groups) and not self._prevent_relearning(
            tombstones, entry, meeting_id=meeting_id,
            changed_scope=bool(entry["scope"]) and any(group["explicit"] for group, _ in groups),
            changed_date=any(group["dated_change"] for group, _ in groups))

    @staticmethod
    def _with_supported_fields(entry, groups):
        if entry["origin"] != "learned" or not groups:
            return entry
        aliases = list(dict.fromkeys(alias for group, _ in groups for alias in group["aliases"]))[:6]
        effective_on = min(group["effective_on"] for group, _ in groups)
        return {**entry, "aliases": aliases, "effective_on": effective_on}

    @staticmethod
    def _plain(entry):
        return {key: entry[key] for key in (
            "id", "version", "kind", "subject", "key", "scope", "text", "aliases", "effective_on",
            "meeting_id", "created_at", "updated_at", "pinned", "origin")}

    def _present(self, entry, groups, *, as_of):
        view = self._plain(entry)
        status = entry["status"]
        if status != "forgotten" and entry["origin"] == "corrected" and not self._qualified(entry, groups):
            status = "unavailable"
        if status == "active":
            if entry["superseded_on"] and entry["superseded_on"] <= as_of:
                status = "superseded"
            elif self._qualified(entry, groups):
                status = "ready" if entry["effective_on"] <= as_of else "pending"
            else:
                status = "pending" if groups else "unavailable"
        if status in {"forgotten", "unavailable"}:
            view["text"] = ""
        view.update(status=status, qualified=self._qualified(entry, groups), superseded_by=entry["superseded_by"], sources=[
            {key: value for key, value in quote.items() if key != "quote"}
            for _, quotes in groups for quote in quotes
        ])
        return view

    def _view(self, db, project, recipient_id, *, expected_version=None, raw_json_out=False):
        quality_view = self._quality_trial()
        today = _today()
        artifact_ask_available = self._artifact_ask_available()
        evolution_enabled = self._memory_evolution_enabled()
        # Decouple _view_cache from unrelated in-process store.write_version bumps.
        # trg_bm_epoch_* + trg_bm_epoch_v2_* + trg_bm_v31_epoch_* cover all memory/meeting/dirty-seg writes;
        # wb_bm_seg_epoch (via trg_bm_seg_epoch_* on wb_segment_meta) tracks final
        # non-disputed segment mutations in O(1) without scanning wb_segment_meta;
        # store.sync_external_version() -> external_version covers out-of-process writes
        # (even if triggers were bypassed or epoch tokens were reset by a legacy client).
        cache_key = (project, recipient_id, quality_view, today, evolution_enabled)
        cache_ver = None
        ext_ver = None
        seg_epoch = _UNSET
        if expected_version is not None:
            bm_epoch, seg_epoch = self._view_cache_epochs(db)
        else:
            bm_epoch = None
        if bm_epoch is not None and seg_epoch is not None and self.store.sync_external_version() == expected_version:
            ext_ver = getattr(self.store, "external_version", 0)
            cache_ver = (ext_ver, bm_epoch, seg_epoch, artifact_ask_available, evolution_enabled, REVIEW_PIPELINE)
            raw_bytes = None
            with self._view_cache_lock:
                cached = self._view_cache.get(cache_key)
                if cached is not None and cached[0] == cache_ver:
                    raw_bytes = cached[1]
                    # Refresh LRU recency
                    self._view_cache.pop(cache_key, None)
                    self._view_cache[cache_key] = cached
            if raw_bytes is not None:
                if raw_json_out:
                    return raw_bytes, artifact_ask_available
                return json.loads(raw_bytes)
        config = self._config(db, project)
        prefix, upper = project + ":", project + ";"
        memo = self._new_memo()
        seg_stats = self._cached_view_segment_stats(
            db, seg_epoch=seg_epoch, ext_ver=ext_ver, expected_version=expected_version
        )
        all_meetings, seg_stats = self._preload_project_validation_caches(
            db, project, memo, include_snapshots=True, seg_stats=seg_stats
        )
        meetings_by_id = memo["meetings"]
        sources_by_mid = memo["sources"]
        jobs_by_mid = {
            row_id[len(prefix):]: json.loads(raw)
            for row_id, raw in db.execute(
                "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                (_JOB, prefix, upper),
            )
        }
        raw_entries = self._project_rows(db, _ENTRY, project)
        visible_raw_entries = [
            entry for entry in raw_entries
            if self._is_well_formed_v10_entry(entry)
            and (quality_view or not (entry.get("quality_only") and entry["origin"] == "learned"))
        ]
        seg_cache = memo["segments"]
        self._prefetch_segments(
            db,
            visible_raw_entries,
            seg_cache,
            include_dependencies=True,
            include_details=quality_view,
        )
        entries = []
        current_claims = {}
        for entry in visible_raw_entries:
            groups = self._valid_groups(db, project, entry, config, local_preview=True, quality_view=quality_view, memo=memo, artifact=True)
            if quality_view and entry["origin"] == "learned" and not groups and entry["status"] != "forgotten":
                if not any(isinstance(g, dict) and g.get("learning_revision") == QUALITY_REVISION and
                           g.get("review_pipeline") == REVIEW_PIPELINE for g in entry["groups"]):
                    continue
            view = self._present(self._with_supported_fields(entry, groups), groups, as_of=today)
            if view["status"] == "ready" and groups and not self._whole_artifact_supported(entry, groups):
                view.update(status="unavailable", qualified=False, text="", artifact_notice="剩余来源不能支持整条记忆，已暂停使用。")
            if not groups and entry["groups"] and entry["text"] and entry["status"] not in {"forgotten", "unavailable"}:
                view.update(status="unavailable", artifact_notice="旧来源授权或依据待核对，此条仅存本机，不向模型发送。")
            if quality_view and view["status"] in {"ready", "pending"} and entry["origin"] == "learned":
                details = {}
                for group, _ in groups:
                    meeting = meetings_by_id.get(group["meeting_id"]) or self._meeting(db, project, group["meeting_id"])
                    for detail in group.get("details", []):
                        quotes = [self._quote(db, meeting, ref, seg_cache=seg_cache, memo=memo) for ref in detail["quotes"]]
                        if all(quotes) and not contains_credential_instruction(
                                detail["text"], *(quote["quote"] for quote in quotes)):
                            details.setdefault(_canonical(detail["text"]), {"text": detail["text"], "sources": [
                                {key: value for key, value in quote.items() if key != "quote"} for quote in quotes]})
                view["details"] = list(details.values())
            view["previous_learning"] = bool(groups) and all(
                group.get("learning_revision") == 2 for group, _ in groups)
            entries.append(view)
            if view["status"] == "ready":
                scope = (entry["family_digest"], entry["scope_digest"], entry["meeting_id"])
                current_claims.setdefault(scope, []).append(view)
        for claims in current_claims.values():
            if len({_claim_text(claim["text"]) for claim in claims}) > 1:
                for claim in claims:
                    claim["status"] = "conflict"
        sources = []
        recipient_mismatch = bool(config["enabled"] and recipient_id and config["recipient_id"] != recipient_id)
        reauth_candidates = []
        archive_allowed = bool(recipient_id and config["recipient_id"] == recipient_id
                               and config.get("allow_archive_sources") is True)
        for meeting in all_meetings:
            if meeting["state"] not in {"active", "ended"} or meeting.get("mode") == "demo":
                continue
            mid = meeting["id"]
            source = sources_by_mid.get(mid) or {}
            if (recipient_id and source.get("recipient_id") == recipient_id
                    and not source.get("excluded") and source.get("allow_archive_sources") is True):
                archive_allowed = True
            raw_job = jobs_by_mid.get(mid) or {}
            seg_total, _, transcript_chars = seg_stats.get(mid, (0, 0, 0))
            if (recipient_mismatch and meeting["state"] == "ended"
                    and not source.get("excluded") and not source.get("reopen_id") and seg_total > 0):
                stale_pending = (raw_job.get("recipient_id") == config["recipient_id"]
                                 and raw_job.get("status") in {"queued", "running", "paused"})
                missed_future = (config.get("learn_future") is True
                                 and (meeting.get("ended_at") or 0) >= config.get("enabled_since", 0)
                                 and raw_job.get("status") != "done")
                if stale_pending or missed_future:
                    reauth_candidates.append((meeting.get("ended_at") or meeting["created_at"], mid))
            job = raw_job if raw_job.get("recipient_id") == recipient_id else {}
            is_current = self._source_allowed(source, config, meeting) and (
                job.get("grant_id") == source["grant_id"] or job.get("error") in {"outcome_unknown", "interrupted", "stopped"})
            retry_visible = (quality_view and self._active(config, recipient_id) and not source.get("excluded")
                             and meeting["state"] == "ended" and self._requires_scoped_retry(job))
            reopen_visible = bool(source.get("reopen_id") and meeting["state"] == "ended" and quality_view)
            if reopen_visible:
                status = "needs_source_authorization"
            elif is_current or retry_visible:
                status = job.get("status", "not_started")
            elif meeting["state"] == "ended" and not source.get("excluded") and not seg_total:
                status = "skipped"
            else:
                status = "not_started"
            collection_limit = is_current and self._at_collection_limit(job)
            sources.append({"meeting_id": mid, "title": meeting["title"], "created_at": meeting["created_at"],
                            "ended_at": meeting.get("ended_at"), "state": meeting["state"],
                            "excluded": bool(source.get("excluded")),
                            "requires_source_authorization": reopen_visible,
                            **({"source_authorization_reason": "legacy_unrecorded"}
                               if reopen_visible and source.get("reopen_reason") == "legacy_unrecorded" else {}),
                            "transcript_chars": transcript_chars,
                            "status": status,
                            "paused_by_user": bool(is_current and status == "paused" and job.get("paused_by_user")),
                            "can_relearn": (not collection_limit and self._source_allowed(source, config, meeting) and
                                            ((quality_view and (status in {"not_started", "failed", "cancelled"}
                                                                or status == "done" and (
                                                                    job.get("review_pipeline") != REVIEW_PIPELINE
                                                                    or self._unclassified_empty_run(job))))
                                             or (status in {"done", "failed"} and
                                                 job.get("learning_revision") != self._learning_revision()))),
                            **({"phase": "review" if job.get("total") and job.get("processed", 0) >= job["total"]
                                else "collect",
                                "learning_phase": (job.get("leased_phase")
                                                   if is_current and job.get("learning_revision") == QUALITY_REVISION
                                                   else None),
                                "chapter_index": ((job.get("chapter_index", 0) + 1)
                                                  if is_current and job.get("chapter_ranges") else 0),
                                "chapter_total": (len(job.get("chapter_ranges") or [])
                                                  if is_current else 0)} if quality_view else {}),
                            "processed": job.get("processed", 0) if is_current else 0,
                            "total": job.get("total", 0) if is_current else 0,
                            **({"review_completed": job.get("review_completed", 0) if is_current else 0,
                                "review_pending": self._pending_reviews(job) if is_current else 0,
                                "collection_incomplete": bool(is_current and job.get("collection_failure")),
                                "partial": bool(is_current and status == "failed" and job.get("review_pending")
                                                and job.get("review_completed"))} if quality_view else {}),
                            "error": ("collection_limit" if collection_limit else job.get("error"))
                                     if is_current or retry_visible else None})
        entries.sort(key=lambda item: (not item["pinned"], -item["updated_at"], item["id"]))
        sources.sort(key=lambda item: -item["created_at"])
        reauth_candidates.sort(key=lambda item: -item[0])
        payload = {"artifact_ask_available": artifact_ask_available, "artifact_authorized": bool(self._active(config, recipient_id) and config.get("artifact_contract") == 1 and config.get("artifact_grant")),
                   "enabled": config["enabled"], "realtime": config["realtime"], "history": config["history"],
                   "cross_meeting_assist": bool(config.get("enabled") and config.get("cross_meeting_assist")),
                   "consent_mode": self._consent_mode(config),
                   "optin_dismissed_keep_old": bool(config.get("optin_dismissed_keep_old")),
                   "capabilities": self._effective_v31_capabilities(config),
                   **({"quality_trial": True, "archive_sources_allowed": archive_allowed}
                      if quality_view else {}),
                   **({"reauth_candidate_ids": [mid for _, mid in reauth_candidates]}
                      if recipient_mismatch else {}),
                   "overview": build_memory_overview(entries, sources),
                   "learn_completed": bool(config.get("learn_completed")),
                   "learning_consent": config.get("learn_future"),
                   "learning_paused": bool(config.get("learning_paused")),
                   "scanning_history": bool(config.get("learn_completed") and config.get("scan_after") is not None),
                   "recipient_match": bool(recipient_id and config["recipient_id"] == recipient_id),
                   "entries": entries, "sources": sources}
        raw_bytes = None
        if (cache_ver is not None
                and self.store.sync_external_version() == expected_version
                and getattr(self.store, "external_version", 0) == ext_ver
                and self._artifact_ask_available() == cache_ver[3]
                and self._memory_evolution_enabled() == cache_ver[4]
                and REVIEW_PIPELINE == cache_ver[5]
                and self._quality_trial() == quality_view
                and _today() == today):
            raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with self._view_cache_lock:
                if (self.store.write_version == expected_version
                        and getattr(self.store, "external_version", 0) == ext_ver
                        and self._artifact_ask_available() == artifact_ask_available
                        and self._memory_evolution_enabled() == evolution_enabled):
                    for key, (version, _) in list(self._view_cache.items()):
                        if version[:3] != cache_ver[:3]:
                            self._view_cache.pop(key, None)
                    self._view_cache.pop(cache_key, None)
                    while len(self._view_cache) >= _MAX_VIEW_CACHE_ENTRIES:
                        self._view_cache.pop(next(iter(self._view_cache)))
                    self._view_cache[cache_key] = (cache_ver, raw_bytes)
        if raw_json_out:
            if raw_bytes is None:
                raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return raw_bytes, artifact_ask_available
        return payload

    def settings(self, principal, recipient_id):
        expected_version = self.store.sync_external_version()
        with self.store.read_transaction() as db:
            project = self._owner(db, principal)
            return self._view(db, project, recipient_id, expected_version=expected_version)

    def settings_json(self, principal, recipient_id, *, extra_fields=None):
        expected_version = self.store.sync_external_version()
        with self.store.read_transaction() as db:
            project = self._owner(db, principal)
            raw_bytes, ask_available = self._view(
                db, project, recipient_id, expected_version=expected_version, raw_json_out=True
            )
        if extra_fields:
            extra_bytes = json.dumps(extra_fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw_bytes) <= 2:
                raw_bytes = extra_bytes
            else:
                raw_bytes = raw_bytes[:-1] + b"," + extra_bytes[1:]
        return raw_bytes, ask_available

    @staticmethod
    def _artifact_claim(entry):
        return _token(json.dumps([entry.get(k) or "" for k in ("kind", "subject", "key", "text", "scope")],
                                 ensure_ascii=False, separators=(",", ":")))

    @staticmethod
    def _whole_artifact_supported(entry, groups):
        if entry["origin"] != "learned":
            return True
        if not entry.get("artifact_reduced") and len(groups) == len(entry["groups"]):
            return True
        for group, quotes in groups:
            if not group.get("grounded"):
                continue
            if group.get("artifact_claim") == BusinessMemory._artifact_claim(entry):
                return True
            # For pre-upgrade cards no independently reviewed payload hash is
            # available. Accept a complete literal statement plus its scope;
            # overlapping keywords or a surviving date never suffice.
            def literal(text):
                return text.strip().rstrip("。.!！").strip()

            whole = literal(entry["text"])
            if entry["scope"] and entry["scope"] not in whole:
                whole = entry["scope"] + "：" + whole
            def without_subject_alias(text):
                # Preserve ordinary names such as 北区项目（NRT）. Only strip a
                # verified ASCII acronym immediately after this exact subject;
                # never erase a scoped clause or arbitrary parenthetical words.
                if not entry.get("subject"):
                    return text
                for alias in group.get("aliases", ()):
                    if re.fullmatch(r"[A-Z][A-Z0-9_-]{1,23}", alias):
                        subject = re.escape(entry["subject"])
                        term = re.escape(alias)
                        pattern = rf"{subject}\s*(?:（{term}）|\({term}\))"
                        text = re.sub(pattern, lambda _: entry["subject"], text, count=1)
                return text

            if any(whole == literal(without_subject_alias(q["quote"])) for q in quotes):
                return True
        return False

    @staticmethod
    def _artifact_ask_available():
        # Local operator rollback: remove this egress route, not owners' cards or unrelated permissions.
        # Malformed explicit values fail closed rather than silently enabling finished-artifact Ask.
        return os.environ.get(FINISHED_MEMORY_ASK_DISABLE_ENV) in (None, "0")

    def artifact_selection(self, db, project, recipient_id, question, *, as_of=None):
        """Select finished project rules for global Ask only. No history anchors, transcript, or jobs."""
        config = self._config(db, project)
        if (not self._artifact_ask_available() or not self._active(config, recipient_id)
                or config.get("artifact_contract") != 1 or not config.get("artifact_grant")):
            return None
        if self._memory_evolution_enabled() and self._has_v31_records(db, project):
            return self._unified_artifact_selection(
                db, project, recipient_id, question, config=config, as_of=as_of,
            )
        today, context = (as_of[:10] if isinstance(as_of, str) and len(as_of) >= 10 else _today()), folded(question)
        query_terms = _recall_query_terms(context)
        if not query_terms:
            return None
        by_family, matches = {}, []
        quality_view = self._quality_trial()
        prefix, upper = project + ":", project + ";"
        raw_sql = "SELECT data FROM records WHERE kind='wb_business_memory_entry' AND id>=? AND id<?"
        scan_sql = """SELECT json_extract(data, '$.subject', '$.key', '$.aliases'),
            json_extract(data,
                '$.status','$.meeting_id','$.effective_on','$.superseded_on',
                '$.origin','$.quality_only','$.family_digest','$.scope_digest'),
            CASE WHEN json_array_length(data,'$.groups')>1
                      OR coalesce(json_extract(data,'$.groups[0].aliases'),'[]')!=coalesce(json_extract(data,'$.aliases'),'[]')
                 THEN data END
            FROM records WHERE kind='wb_business_memory_entry' AND id>=? AND id<?"""
        cjk_terms = tuple(t for t in query_terms if not t.isascii())
        ascii_terms = tuple(t for t in query_terms if t.isascii())
        topical_families = set()
        for search_json, rest_json, extra_raw in db.execute(scan_sql, (prefix, upper)):
            if extra_raw is None:
                # Fast precheck on projected [subject, key, aliases] JSON before json.loads.
                # Any backslash escape or non-ASCII non-basic-CJK char (fullwidth dot `．`,
                # `℃`, `Ⅱ`, fullwidth ASCII, compatibility forms) bypasses straight to
                # json.loads + NFKC folded() matching for zero false negatives.
                head = search_json or ""
                hit = False
                for term in cjk_terms:
                    if term in head:
                        hit = True
                        break
                if not hit and ascii_terms:
                    lowered = head.lower()
                    for term in ascii_terms:
                        if term in lowered:
                            hit = True
                            break
                if not hit and ("\\" in head or _NON_ASCII_NON_CJK_RE.search(head)):
                    hit = True
                if not hit:
                    continue
            subj, key, aliases = json.loads(search_json)
            status, mid, eff_on, sup_on, origin, q_only, fam_d, scope_d = json.loads(rest_json)
            if (status != "active" or mid is not None
                    or eff_on > today
                    or sup_on and sup_on <= today):
                continue
            if not quality_view and q_only and origin == "learned":
                continue
            pair = (fam_d, scope_d)
            if pair in topical_families:
                continue
            if extra_raw is not None:
                entry = json.loads(extra_raw)
                coarse_terms = " ".join([subj or "", key or "", *(aliases or ()),
                                        *(alias for group in entry["groups"] for alias in group.get("aliases", ()))])
            else:
                coarse_terms = " ".join([subj or "", key or "", *(aliases or ())])
            if query_terms.intersection(_recall_query_terms(folded(coarse_terms))):
                topical_families.add(pair)
        if not topical_families:
            return None
        # Scope the expensive evidence reads to potentially relevant families,
        # not merely individual ranking hits: their usable siblings still count.
        candidate_pairs_entries = []
        if len(topical_families) <= 64:
            for pair in topical_families:
                fam_digest, scope_digest = pair
                for card in self._family_entries(db, project, fam_digest, scope_digest):
                    if (card["status"] != "active" or card.get("meeting_id") is not None
                            or card["effective_on"] > today
                            or card.get("superseded_on") and card["superseded_on"] <= today):
                        continue
                    if not quality_view and card.get("quality_only") and card["origin"] == "learned":
                        continue
                    candidate_pairs_entries.append((pair, card))
        else:
            for (encoded,) in db.execute(raw_sql, (prefix, upper)):
                card = json.loads(encoded)
                if (card.get("status") != "active" or card.get("meeting_id") is not None
                        or card["effective_on"] > today
                        or card.get("superseded_on") and card["superseded_on"] <= today):
                    continue
                if not quality_view and card.get("quality_only") and card["origin"] == "learned":
                    continue
                pair = (card["family_digest"], card["scope_digest"])
                if pair in topical_families:
                    candidate_pairs_entries.append((pair, card))
        if not candidate_pairs_entries:
            return None
        memo = self._new_memo()
        candidate_entries = [card for _, card in candidate_pairs_entries]
        self._prefetch_segments(db, candidate_entries, memo["segments"], include_dependencies=True)
        if len(candidate_entries) > 200:
            self._preload_project_validation_caches(db, project, memo, include_snapshots=quality_view)
        else:
            self._prefetch_meetings_and_sources(db, project, candidate_entries, memo)
            self._prefetch_artifact_caches(db, project, candidate_entries, memo)
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        for pair, entry in candidate_pairs_entries:
            if contains_credential_instruction(entry["text"], entry["subject"], entry["key"], entry["scope"]):
                continue
            groups = self._valid_groups(db, project, entry, config, quality_view=quality_view, memo=memo, artifact=True)
            effective = self._with_supported_fields(entry, groups)
            if effective["effective_on"] > today or not self._may_use(effective, groups, None, tombstones):
                continue
            # Only usable claims can conflict; apply relevance and budget
            # after this so a lower-scoring usable sibling can still conflict.
            by_family.setdefault(pair, set()).add(_claim_text(effective["text"]))
            # A generic key (e.g. “验收”) must not export unrelated projects' cards.
            # Require an object/topic match, not just similar boilerplate in rule text.
            if (len(entry["text"]) > 400 or len(entry["scope"]) > 120
                    or entry["scope"] and not _has(entry["scope"], context)):
                continue  # Never truncate off conditions or interchange a different scope.
            live_topics = " ".join([effective["subject"], effective["key"], *effective["aliases"]])
            if not query_terms.intersection(_recall_query_terms(folded(live_topics))):
                continue  # A revoked source's old alias cannot make a generic key relevant again.
            score, _ = _recall_match(effective, context, query_terms)
            if not score:
                continue
            card = {k: effective[k] for k in ("id", "version", "text", "scope", "effective_on")}
            matches.append((score, pair, card))
        cards = [card for _, family, card in sorted(matches, key=lambda m: (-m[0], m[2]["id"]))
                 if len(by_family[family]) == 1][:3]
        return {"epoch": config["artifact_grant"], "cards": cards} if cards else None

    def ask_recall(self, db, project, recipient_id, scope, authorized, question):
        """Return authorized local aliases and transcript segment anchors across all memory kinds."""
        config = self._config(db, project)
        if not self._active(config, recipient_id):
            return {"aliases": [], "anchors": {}}
        quality_view = self._quality_trial()
        today = _today()
        aliases, seen_aliases = [], set()
        allowed = {}
        sql_quality = (
            "" if quality_view else
            "AND (json_extract(data,'$.origin')!='learned' OR NOT coalesce(json_extract(data,'$.quality_only'),0))"
        )
        rows = db.execute(f"""SELECT data FROM records
            WHERE kind='wb_business_memory_entry' AND json_extract(data,'$.status')='active'
              AND substr(id, 1, instr(id, ':') - 1)=?
              {sql_quality}
            ORDER BY json_extract(data,'$.updated_at') DESC, id LIMIT ?""",
                          (project, _MAX_RECALL_CANDIDATES))
        context = folded(question)
        query_terms = _recall_query_terms(context)
        candidates = []
        qualified_cache = {}
        memo = self._new_memo()
        for row in rows:
            entry = json.loads(row[0])
            if (entry["meeting_id"] and entry["meeting_id"] != scope
                    or entry["superseded_on"] and entry["superseded_on"] <= today):
                continue
            candidates.append(entry)

        def validate_entry(entry):
            if entry["id"] in qualified_cache:
                return qualified_cache[entry["id"]]
            valid = [(group, quotes) for group, quotes in self._valid_groups(
                db, project, entry, config, quality_view=quality_view, memo=memo) if group["effective_on"] <= today]
            groups = []
            for group, quotes in valid:
                mid = group["meeting_id"]
                if scope and mid != scope:
                    continue
                if mid not in allowed:
                    allowed[mid] = authorized(mid)
                if allowed[mid]:
                    groups.append((group, quotes))
            effective = self._with_supported_fields(entry, groups)
            ok = (effective["effective_on"] <= today and self._qualified(entry, groups)
                  and self._whole_artifact_supported(entry, valid))
            qualified_cache[entry["id"]] = (ok, effective, groups)
            return ok, effective, groups

        canonical_expansions = []
        term_hits = []
        for entry in candidates:
            if entry["kind"] != "term":
                continue
            score, term_hit = _recall_match(entry, context, query_terms)
            if score and term_hit:
                term_hits.append(entry)
        if term_hits:
            self._prefetch_meetings_and_sources(db, project, term_hits, memo)
            self._prefetch_segments(db, term_hits, memo["segments"], include_dependencies=False)
        for entry in term_hits:
            ok, effective, _ = validate_entry(entry)
            if not ok:
                continue
            subject = (effective.get("subject") or "").strip()
            targets = [effective["key"]]
            if len(subject) >= 2 and folded(subject) != folded(effective["key"]):
                targets.append(subject)
            for alias in effective["aliases"]:
                for target in targets:
                    if folded(alias) == folded(target):
                        continue
                    pair = (alias, target)
                    if pair not in seen_aliases:
                        seen_aliases.add(pair)
                        aliases.append(pair)
                        canonical_expansions.append(target)
                        if len(aliases) >= 12:
                            break
                if len(aliases) >= 12:
                    break
            if len(aliases) >= 12:
                break

        expanded_context = folded(" ".join((question, *canonical_expansions))) if canonical_expansions else context
        expanded_terms = _recall_query_terms(expanded_context) if canonical_expansions else query_terms

        scored_candidates = []
        for entry in candidates:
            score, _ = _recall_match(entry, expanded_context, expanded_terms)
            if score:
                scored_candidates.append((score, entry))
        if scored_candidates:
            unvalidated = [entry for _, entry in scored_candidates if entry["id"] not in qualified_cache]
            if unvalidated:
                self._prefetch_meetings_and_sources(db, project, unvalidated, memo)
                self._prefetch_segments(db, unvalidated, memo["segments"], include_dependencies=False)
        entries_by_meeting = {}
        for score, entry in scored_candidates:
            ok, effective, groups = validate_entry(entry)
            if not ok:
                continue
            for group, quotes in groups:
                mid = group["meeting_id"]
                valid_quotes = [
                    {"segment_id": quote["segment_id"], "revision": quote["revision"]}
                    for quote in quotes if "segment_id" in quote and "revision" in quote
                ]
                if valid_quotes:
                    entries_by_meeting.setdefault(mid, []).append(
                        (score, entry["updated_at"], entry["id"], valid_quotes)
                    )
        anchors = {}
        ordered_meetings = sorted(
            entries_by_meeting.items(),
            key=lambda item: (-max(hit[0] for hit in item[1]), -max(hit[1] for hit in item[1]), item[0]),
        )
        for mid, hits in ordered_meetings[:_MAX_RECALL_MEETINGS]:
            ranked_hits = sorted(hits, key=lambda hit: (-hit[0], -hit[1], hit[2]))
            bucket, seen_segments = [], set()
            round_index = 0
            while len(bucket) < _MAX_RECALL_ANCHORS:
                added = False
                for _, _, _, valid_quotes in ranked_hits:
                    if len(bucket) >= _MAX_RECALL_ANCHORS:
                        break
                    for quote in valid_quotes[round_index:]:
                        sid = quote["segment_id"]
                        if sid not in seen_segments:
                            seen_segments.add(sid)
                            bucket.append(quote)
                            added = True
                            break
                if not added:
                    break
                round_index += 1
            if bucket:
                anchors[mid] = bucket
        return {"aliases": aliases[:12], "anchors": anchors}

    def ask_meeting_overview_anchors(self, db, project, recipient_id, meeting_id, authorized, limit=6):
        """Return authorized segment anchors for a single meeting overview across all memory kinds."""
        config = self._config(db, project)
        if not self._active(config, recipient_id) or not authorized(meeting_id):
            return []
        quality_view = self._quality_trial()
        today = _today()
        entry_ids = self._seg_ref_entry_ids_read_safe(db, project, meeting_id)
        entries = self._read_active_entries_sorted(db, project, entry_ids, quality_view=quality_view)
        candidates = []
        for entry in entries:
            if (entry["meeting_id"] and entry["meeting_id"] != meeting_id
                    or entry["superseded_on"] and entry["superseded_on"] <= today):
                continue
            if not any(g["meeting_id"] == meeting_id and g["effective_on"] <= today for g in entry["groups"]):
                continue
            candidates.append(entry)
        memo = self._new_memo()
        if candidates:
            self._prefetch_meetings_and_sources(db, project, candidates, memo)
            self._prefetch_segments(db, candidates, memo["segments"], include_dependencies=False)
        by_kind = {"rule": [], "verification": [], "term": []}
        seen = set()
        for entry in candidates:
            valid = [(group, quotes) for group, quotes in self._valid_groups(
                db, project, entry, config, quality_view=quality_view, memo=memo) if group["effective_on"] <= today]
            groups = [(group, quotes) for group, quotes in valid if group["meeting_id"] == meeting_id]
            effective = self._with_supported_fields(entry, groups)
            if (effective["effective_on"] > today or not self._qualified(entry, groups)
                    or not self._whole_artifact_supported(entry, valid)):
                continue
            bucket = by_kind.setdefault(entry["kind"], [])
            for _, quotes in groups:
                for quote in quotes:
                    sid = quote.get("segment_id")
                    rev = quote.get("revision")
                    if sid and rev is not None and sid not in seen:
                        seen.add(sid)
                        bucket.append({"segment_id": sid, "revision": rev})
                        break
        anchors = []
        while len(anchors) < limit and any(by_kind.values()):
            for kind in ("rule", "verification", "term"):
                if by_kind[kind] and len(anchors) < limit:
                    anchors.append(by_kind[kind].pop(0))
        return anchors

    def ask_corrected_terms(self, db, project, recipient_id, citations):
        """Extract verified 2-char CJK name/term corrections grounded in the cited utterances."""
        config = self._config(db, project)
        if not citations or not self._active(config, recipient_id):
            return []
        cited_by_key = {
            (c["meeting_id"], c["segment_id"]): (c["revision"], c["text"])
            for c in citations if c.get("meeting_id") and c.get("segment_id") and c.get("text")
        }
        if not cited_by_key:
            return []
        quality_view = self._quality_trial()
        today = _today()
        by_meeting = {}
        for mid, sid in cited_by_key:
            by_meeting.setdefault(mid, []).append(sid)
        matched_ids = []
        for mid, sids in by_meeting.items():
            eids = self._seg_ref_entry_ids_read_safe(db, project, mid, sids)
            if eids is None:
                matched_ids = None
                break
            matched_ids.extend(eids)
        entries = self._read_active_entries_sorted(
            db, project, matched_ids, quality_view=quality_view, corrected_only=True
        )
        candidates = []
        for entry in entries:
            if entry["superseded_on"] and entry["superseded_on"] <= today:
                continue
            candidates.append(entry)
        memo = self._new_memo()
        if candidates:
            self._prefetch_meetings_and_sources(db, project, candidates, memo)
            self._prefetch_segments(db, candidates, memo["segments"], include_dependencies=False)
        terms, seen = [], set()
        for entry in candidates:
            groups = [
                (group, quotes)
                for group, quotes in self._valid_groups(db, project, entry, config, quality_view=quality_view, memo=memo)
                if group["effective_on"] <= today
            ]
            effective = self._with_supported_fields(entry, groups)
            if effective["effective_on"] > today or not self._qualified(entry, groups):
                continue
            matched_texts = []
            for _, quotes in groups:
                for quote in quotes:
                    key = (quote.get("meeting_id"), quote.get("segment_id"))
                    cited = cited_by_key.get(key)
                    if cited and cited[0] == quote.get("revision") and cited[1] not in matched_texts:
                        matched_texts.append(cited[1])
            if not matched_texts:
                continue
            raw_all = "\n".join(matched_texts)
            corr_text = " ".join(filter(None, (effective.get("subject"), effective.get("key"), effective.get("text"))))
            for match in re.finditer(r"([\u4e00-\u9fff])([\u4e00-\u9fff])([\u4e00-\u9fff]{2})", corr_text):
                c1, c2, ctx = match.groups()
                corr_w = c1 + c2
                if c1 in _CORRECTED_TERM_STOP_CHARS or c2 in _CORRECTED_TERM_STOP_CHARS or corr_w in raw_all:
                    continue
                pattern = re.escape(c1) + r"([\u4e00-\u9fff])(?:的|那个|这个|这|那)*" + re.escape(ctx)
                for raw_match in re.finditer(pattern, raw_all):
                    r2 = raw_match.group(1)
                    raw_w = c1 + r2
                    if r2 == c2 or r2 in _CORRECTED_TERM_STOP_CHARS or raw_w in corr_text:
                        continue
                    pair = (raw_w, corr_w)
                    if pair not in seen:
                        seen.add(pair)
                        terms.append({"kind": "term", "mentioned_as": raw_w, "preferred_as": corr_w})
                        if len(terms) >= 12:
                            return terms
        return terms

    def ask_aliases(self, db, project, recipient_id, scope, authorized, question):
        """Use terms locally. The answer prompt only receives eligible source excerpts."""
        return self.ask_recall(db, project, recipient_id, scope, authorized, question)["aliases"]

    def ask_replay_recall(self, db, project, recipient_id, scope, question, *, as_of, grant, source_id,
                          configured_terms=()):
        """Return source-bound alias hints and segment anchors from published A cores for isolated replay."""
        config = self._config(db, project)
        if not self._active(config, recipient_id):
            return {"aliases": {}, "anchors": {}, "anchor_bindings": {}}
        context, day = folded(question), datetime.fromtimestamp(as_of).date().isoformat()
        query_terms = _recall_query_terms(context)
        choices, anchor_hits = {}, []
        rows = db.execute("""SELECT data FROM records
            WHERE kind='wb_business_memory_entry' AND json_extract(data,'$.status')='active'
              AND substr(id, 1, instr(id, ':') - 1)=?
              AND json_extract(data,'$.origin')='learned'
            ORDER BY json_extract(data,'$.updated_at') DESC, id LIMIT ?""",
                          (project, _MAX_RECALL_CANDIDATES))
        candidates, validated_cache = [], {}
        memo = self._new_memo()
        for row in rows:
            entry = json.loads(row[0])
            if (entry["meeting_id"] and entry["meeting_id"] != scope) or (
                    entry["superseded_on"] and entry["superseded_on"] <= day):
                continue
            candidates.append(entry)

        def validate_replay_entry(entry):
            if entry["id"] in validated_cache:
                return validated_cache[entry["id"]]
            groups, bindings, group_bindings = [], {}, []
            for group, quotes in self._valid_groups(db, project, entry, config, quality_view=True, memo=memo):
                mid = group["meeting_id"]
                published_at = group.get("published_at")
                if (group.get("review_pipeline") != REVIEW_PIPELINE or published_at is None
                        or int(published_at) > as_of or int(group["meeting_at"]) > as_of
                        or group["effective_on"] > day or (scope and mid != scope)):
                    continue
                authorization = grant(mid)
                if authorization is None:
                    continue
                manual_refs = [{"meeting_id": mid, "summary_anchor": ref["anchor"], "revision": ref["revision"]}
                               for ref in group.get("review_manual_refs", ())]
                source_ids = tuple(sorted({source_id(db, quote) for quote in quotes + manual_refs}, key=str))
                if not source_ids or None in source_ids:
                    continue
                groups.append((group, quotes))
                binding = (entry["id"], entry["version"], mid, authorization, group["grant_id"], published_at,
                           _token(json.dumps(group["snapshot"], sort_keys=True)),
                           group.get("archive_version", ""), source_ids)
                for alias in group["aliases"]:
                    bindings.setdefault(alias, []).append(binding)
                group_bindings.append((mid, quotes, binding))
            effective = self._with_supported_fields(entry, groups)
            ok = self._qualified(entry, groups)
            validated_cache[entry["id"]] = (ok, effective, bindings, group_bindings)
            return ok, effective, bindings, group_bindings

        canonical_expansions = []
        for entry in candidates:
            if entry["kind"] != "term":
                continue
            alias_match = any(mentions(context, word) for word in (
                entry["key"], *entry["aliases"],
                *(alias for group in entry["groups"] for alias in group.get("aliases", ())),
            ))
            if not alias_match:
                continue
            ok, effective, bindings, _ = validate_replay_entry(entry)
            if not ok:
                continue
            for alias in effective["aliases"]:
                key = effective["key"]
                if folded(alias) != folded(key) and any(mentions(context, word) for word in (alias, key)):
                    choices.setdefault(folded(alias), {}).setdefault((alias, key), []).extend(bindings[alias])
                    canonical_expansions.append(key)

        expanded_context = folded(" ".join((question, *canonical_expansions))) if canonical_expansions else context
        expanded_terms = _recall_query_terms(expanded_context) if canonical_expansions else query_terms

        for entry in candidates:
            if (entry["kind"] == "term" and configured_terms and any(
                    folded(word) in configured_terms for word in (entry["key"], *entry["aliases"]))):
                continue
            score, _ = _recall_match(entry, expanded_context, expanded_terms)
            if not score:
                continue
            ok, _, _, group_bindings = validate_replay_entry(entry)
            if not ok:
                continue
            for mid, quotes, binding in group_bindings:
                for quote in quotes:
                    if "segment_id" in quote and "revision" in quote:
                        anchor_hits.append((
                            score, entry["updated_at"], mid,
                            {"segment_id": quote["segment_id"], "revision": quote["revision"]},
                            binding,
                        ))
        # A name with competing meanings cannot expand the retrieval scope.
        selected = [next(iter(values.items())) for values in choices.values() if len(values) == 1]
        anchors, anchor_bindings, seen_anchors = {}, {}, set()
        for _, _, mid, ref, binding in sorted(
            anchor_hits, key=lambda item: (-item[0], -item[1], item[2], item[3]["segment_id"])
        ):
            if mid not in anchors and len(anchors) >= _MAX_RECALL_MEETINGS:
                continue
            bucket = anchors.setdefault(mid, [])
            anchor_key = (mid, ref["segment_id"])
            if anchor_key not in seen_anchors and len(bucket) < _MAX_RECALL_ANCHORS:
                seen_anchors.add(anchor_key)
                bucket.append(ref)
                anchor_bindings.setdefault(("__anchor__", mid), set()).add(binding)
        return {
            "aliases": {pair: frozenset(values) for pair, values in selected[:12]},
            "anchors": anchors,
            "anchor_bindings": {key: frozenset(values) for key, values in anchor_bindings.items()},
        }

    def ask_replay_aliases(self, db, project, recipient_id, scope, question, *, as_of, grant, source_id):
        """Return source-bound alias hints from published A cores for an isolated replay."""
        return self.ask_replay_recall(
            db, project, recipient_id, scope, question, as_of=as_of, grant=grant, source_id=source_id
        )["aliases"]

    def edit(self, principal, data, entry_id=None):
        expected_version = data.get("expected_version") if isinstance(data, dict) else None
        if expected_version is not None:
            require(type(expected_version) is int and expected_version > 0, "记忆版本无效", 400)
            data = {key: value for key, value in data.items() if key != "expected_version"}
        try:
            item = MemoryEdit.model_validate(data).model_dump()
        except ValidationError:
            raise LiveError("请核对记忆内容、范围和生效日期", 400) from None
        item["effective_on"] = item["effective_on"] or _today()
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            if entry_id is None:
                self._mark_correction(db, project)
                return self._new_entry(db, project, item, origin="manual")
            entry = self._read(db, _ENTRY, _entry_key(project, entry_id))
            require(entry and entry["status"] not in {"forgotten", "unavailable"}, "这条记忆已不可用", 404)
            require(expected_version is None or entry["version"] == expected_version, "记忆已有新版本，请刷新后再修改", 409)
            if all(entry[key] == value for key, value in item.items()):
                return entry
            origin = "manual" if entry["origin"] == "manual" else "corrected"
            changes = {}
            if origin == "corrected":
                config = self._config(db, project)
                quality = self._quality_trial() and (entry.get("quality_only") or any(
                    group.get("learning_revision") == QUALITY_REVISION for group in entry["groups"]))
                applicable = [group for group in entry["groups"]
                              if not quality or group.get("learning_revision") == QUALITY_REVISION]
                groups = self._valid_groups(db, project, {**entry, "groups": applicable}, config, include_legacy=True, artifact=True)
                require(groups and len(groups) == len(applicable), "记忆依据已变更，请重新读取", 409)
                if quality:
                    changes.update(quality_only=True, groups=applicable)
                self._mark_correction(db, project)
            self._revise(db, project, entry, **item, **changes, origin=origin, asserted_at=time.time())
            return entry

    def _mark_correction(self, db, project):
        if self._quality_trial():
            config = self._config(db, project)
            config["corrections_version"] = uuid4().hex
            self.store._put(db, _SETTINGS, project, config)

    def action(self, principal, entry_id, action, meeting_id=None, *, expected_version=None, question_id=None):
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            key = _entry_key(project, entry_id)
            entry = self._read(db, _ENTRY, key)
            require(entry, "这条记忆已不可用", 404)
            require(expected_version is None or entry["version"] == expected_version, "记忆已有新版本，请刷新后再修改", 409)
            if action in {"remember", "forget", "only_meeting", "disable", "enable"}:
                self._mark_correction(db, project)
            if action == "remember":
                require(entry["status"] == "forgotten", "这条记忆仍可用", 409)
                self._delete(db, _FORGOTTEN, key)
                self._delete(db, _ENTRY, key)
                self._sync_seg_ref(db, project, entry_id, None)
                db.execute("DELETE FROM wb_business_memory_terms WHERE project=? AND entry_id=?", (project, entry_id))
                self._bump_memory(db, project)
                return
            require(entry["status"] != "forgotten", "请先允许重新学习", 409)
            if action in {"pin", "unpin"}:
                self._revise(db, project, entry, pinned=action == "pin")
            elif action in {"disable", "enable"}:
                require(action == "disable" or bool(entry["text"]), "这条记忆已失去依据", 409)
                self._revise(db, project, entry, status="disabled" if action == "disable" else "active")
            elif action == "forget":
                require(entry["text"], "这条记忆已失去依据", 409)
                with self._view_cache_lock:
                    self._view_cache.clear()
                db.execute("PRAGMA secure_delete=ON")
                self.store._put(db, _FORGOTTEN, key, {**self._fingerprint(entry), "entry_id": entry_id,
                                                     "allowed_meeting": None, "created_at": time.time()})
                self._revise(db, project, entry, text="", aliases=[], groups=[], subject="", key="", scope="",
                             pinned=False, status="forgotten")
            elif action == "only_meeting":
                meeting = self._meeting(db, project, meeting_id) if meeting_id else None
                require(meeting and meeting["state"] in {"active", "ended"}, "请选择可用会议", 404)
                require(entry["text"], "这条记忆已失去依据", 409)
                self.store._put(db, _FORGOTTEN, key, {**self._fingerprint(entry), "entry_id": entry_id,
                                                     "allowed_meeting": meeting_id, "created_at": time.time()})
                self._revise(db, project, entry, meeting_id=meeting_id, only_meeting_selected=True)
            elif action == "irrelevant":
                question = self._read(db, "wb_question", question_id) if question_id else None
                require(question and question["project_id"] == project and question["meeting_id"] == meeting_id
                        and {"id": entry_id, "version": entry["version"]} in
                        (question.get("memory_used") or {}).get("entries", []),
                        "这条记忆已不在问题的查证依据中，请刷新", 409)
                ignored = entry.get("ignored_meetings", [])
                if meeting_id not in ignored:
                    self._revise(db, project, entry, ignored_meetings=[*ignored[-99:], meeting_id])
            else:
                raise LiveError("请选择可用的记忆操作", 400)

    @staticmethod
    def _match_entry(entry, text, meeting_id):
        direct = _has(entry["subject"], text)
        alias = any(_has(word, text) for word in entry["aliases"])
        topic = _has(entry["key"], text)
        if not (direct or alias) or not (topic or direct and entry["kind"] == "term"):
            return None
        if entry["scope"] and entry["meeting_id"] != meeting_id and not _has(entry["scope"], text):
            return None
        return direct

    @staticmethod
    def _in_period(entry, meeting, as_of):
        return (entry["status"] == "active" and entry["effective_on"] <= as_of
                and meeting["id"] not in entry.get("ignored_meetings", [])
                and (entry["meeting_id"] is None or entry["meeting_id"] == meeting["id"])
                and not (entry["superseded_on"] and entry["superseded_on"] <= as_of))

    def _selection_context(self, db, project, meeting, recipient_id):
        config = self._config(db, project)
        fresh = self._meeting(db, project, meeting["id"])
        if (not self._active(config, recipient_id, realtime=True) or not fresh
                or fresh["state"] not in {"active", "ended", "analyzing"}
                or fresh.get("mode") == "demo" or not self._current_model_allowed(db, fresh)):
            return None
        return config, fresh, _today(fresh["created_at"])

    def match(self, actor, meeting, texts, recipient_id, *, detection=False):
        """Read only, with a small deadline. No match is safe on contention or ambiguity."""
        text = texts if isinstance(texts, str) else " ".join(texts)
        text = text[-6000:]
        if len(text) < 2:
            return {}
        deadline = time.monotonic() + _MATCH_SECONDS
        try:
            with self.store.read_transaction() as db:
                db.execute("PRAGMA busy_timeout=8")
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
                try:
                    project = actor["project_id"]
                    self.store._acl(db, actor, project, {"agent"})
                    context = self._selection_context(db, project, meeting, recipient_id)
                    if not context:
                        return {}
                    config, current, as_of = context
                    prefixes = _recent_pairs(_canonical(text), 800)
                    rows = db.execute("""SELECT DISTINCT t.entry_id FROM json_each(?) AS p
                        CROSS JOIN wb_business_memory_terms AS t ON t.project=? AND t.prefix=p.value
                        LIMIT ?""", (json.dumps(prefixes), project, _MAX_MATCH_CANDIDATES + 1)).fetchall()
                    if len(rows) > _MAX_MATCH_CANDIDATES:
                        return {}
                    tombstones = self._project_rows(db, _FORGOTTEN, project)
                    memo = self._new_memo()
                    cand_entries = [
                        entry for entry in self._read_entries(db, project, [eid for (eid,) in rows])
                        if self._in_period(entry, current, as_of)
                    ]
                    if cand_entries:
                        self._prefetch_meetings_and_sources(db, project, cand_entries, memo)
                        self._prefetch_segments(db, cand_entries, memo["segments"], include_dependencies=False)
                    matched = []
                    for entry in cand_entries:
                        if time.monotonic() >= deadline:
                            return {}
                        groups = [(group, quotes) for group, quotes in self._valid_groups(
                            db, project, entry, config, before=current["created_at"], memo=memo) if group["grounded"]]
                        entry = self._with_supported_fields(entry, groups)
                        if not self._in_period(entry, current, as_of):
                            continue
                        direct = self._match_entry(entry, text, current["id"])
                        if direct is None:
                            continue
                        if not self._may_use(entry, groups, current["id"], tombstones):
                            continue
                        matched.append((entry, groups, direct))
                    direct_subjects = {_canonical(item["subject"]) for item, _, direct in matched if direct}
                    subjects = direct_subjects or {_canonical(item["subject"]) for item, _, _ in matched}
                    if len(subjects) != 1:
                        return {}
                    matched = [(entry, groups) for entry, groups, _ in matched if _canonical(entry["subject"]) in subjects]
                    families = {}
                    for entry, groups in matched:
                        families.setdefault(self._family(entry), []).append((entry, groups))
                    allowed, conflicts = [], []
                    for alternatives in families.values():
                        local = [row for row in alternatives if row[0]["meeting_id"] == current["id"]]
                        alternatives = local or alternatives
                        claims = {_claim_text(entry["text"]) for entry, _ in alternatives}
                        if len(claims) > 1:
                            conflicts.extend({"id": entry["id"], "version": entry["version"]}
                                             for entry, _ in alternatives)
                            continue
                        allowed.append(max(alternatives, key=lambda row: (row[0]["pinned"], row[0]["effective_on"])))
                    entries, refs, history = [], {}, []
                    remaining = _MAX_CONTEXT_CHARS
                    for entry, groups in sorted(allowed, key=lambda row: (not row[0]["pinned"], row[0]["key"])):
                        if time.monotonic() >= deadline:
                            return {}
                        if detection and (not self._qualified_for_detection(entry, groups) or not _has(entry["key"], text)):
                            continue
                        view = self._plain(entry)
                        length = sum(len(view[key]) for key in ("subject", "key", "scope", "text"))
                        if len(entries) == _MAX_MATCH_ENTRIES or length > remaining:
                            continue
                        entries.append(view)
                        remaining -= length
                        refs[entry["id"]] = [self._dependency(quote) for _, quotes in groups for quote in quotes]
                        if not detection and config["history"]:
                            for _, quotes in groups:
                                for quote in quotes:
                                    if len(history) < 2 and len(quote["quote"]) <= remaining:
                                        history.append(quote)
                                        remaining -= len(quote["quote"])
                    if time.monotonic() >= deadline or not (entries or conflicts):
                        return {}
                    return {"epoch": config["epoch"], "memory_revision": config.get("memory_revision", ""),
                            "recipient_id": recipient_id, "meeting_id": current["id"], "detection": detection,
                            "permission": self._permission(current), "entries": entries, "references": refs,
                            "conflicts": conflicts, "history_references": history}
                finally:
                    db.set_progress_handler(None, 0)
                    try:
                        db.execute("PRAGMA busy_timeout=10000")
                    except sqlite3.Error:
                        pass
        except (sqlite3.OperationalError, LiveError):
            return {}

    @staticmethod
    def _dependency(quote):
        return [quote["meeting_id"], quote["segment_id"], quote["revision"], quote["event_seq"], _token(quote["quote"])]

    def check_match(self, db, actor, current_meeting, selection, recipient_id, *, detection=False):
        if not selection:
            return
        project = actor["project_id"]
        self.store._acl(db, actor, project, {"agent"})
        context = self._selection_context(db, project, current_meeting, recipient_id)
        message = "会中记忆许可或依据已变更"
        require(context, message, 409)
        config, meeting, as_of = context
        require(selection["epoch"] == config["epoch"] and selection["recipient_id"] == recipient_id
                and selection["memory_revision"] == config.get("memory_revision", "")
                and selection["meeting_id"] == meeting["id"] and selection["permission"] == self._permission(meeting)
                and selection["detection"] is detection
                and (not selection["history_references"] or config["history"] and not detection), message, 409)
        all_dependencies = []
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        memo = self._new_memo()
        for selected in selection["entries"]:
            entry = self._read(db, _ENTRY, _entry_key(project, selected["id"]))
            require(entry, message, 409)
            groups = [(group, quotes) for group, quotes in self._valid_groups(
                db, project, entry, config, before=meeting["created_at"], memo=memo) if group["grounded"]]
            entry = self._with_supported_fields(entry, groups)
            require(self._plain(entry) == selected and self._in_period(entry, meeting, as_of), message, 409)
            dependencies = [self._dependency(quote) for _, quotes in groups for quote in quotes]
            require(self._may_use(entry, groups, meeting["id"], tombstones)
                    and dependencies == selection["references"][entry["id"]]
                    and (not detection or self._qualified_for_detection(entry, groups)), message, 409)
            all_dependencies.extend(dependencies)
        for quote in selection["history_references"]:
            require(self._dependency(quote) in all_dependencies, message, 409)

    def public_entries(self, db, project, selection, *, config=None, memo=None, as_of=None):
        """Resolve model inputs to local details, including still-valid evidence links."""
        if config is None:
            config = self._config(db, project)
        if memo is None:
            memo = self._new_memo()
        if as_of is None:
            as_of = _today()
        entry_cache = memo.setdefault("entries", {})
        entries = []
        for name in ("entries", "conflicts"):
            for selected in selection.get(name, []):
                ekey = _entry_key(project, selected["id"])
                if ekey not in entry_cache:
                    entry_cache[ekey] = self._read(db, _ENTRY, ekey)
                entry = entry_cache[ekey]
                if entry and entry["version"] == selected["version"]:
                    groups = self._valid_groups(db, project, entry, config, memo=memo)
                    view = self._present(entry, groups, as_of=as_of)
                    if view["text"] and self._whole_artifact_supported(entry, groups):
                        if name == "conflicts":
                            view["status"] = "conflict"
                        entries.append(view)
        return entries

    # ------------------------------------------------------------------
    # V3.1 Phase B: v11 storage, v10/v11 dual-read, cross-gen retirement,
    # independent wb_memory_fact_job lifecycle, time revision, and Ask settlement.
    # ------------------------------------------------------------------

    _V11_ASPECT_SYNONYMS = {
        "服务器数量": "equipment_quantity",
        "生产服务器数量": "equipment_quantity",
        "设备数量": "equipment_quantity",
        "设备台数": "equipment_quantity",
        "机器数量": "equipment_quantity",
        "机器台数": "equipment_quantity",
        "主机数量": "equipment_quantity",
        "台数": "equipment_quantity",
        "数量": "equipment_quantity",
        "server_count": "equipment_quantity",
        "device_count": "equipment_quantity",
        "machine_count": "equipment_quantity",
        "quantity": "equipment_quantity",
        "equipment_count": "equipment_quantity",
        "equipment_quantity": "equipment_quantity",
        "验收规则": "acceptance_rule",
        "验收标准": "acceptance_rule",
        "验收要求": "acceptance_rule",
        "样机验收": "acceptance_rule",
        "试制机交验": "acceptance_rule",
        "交验要求": "acceptance_rule",
        "交验": "acceptance_rule",
        "验收": "acceptance_rule",
        "acceptance_rule": "acceptance_rule",
        "维修规则": "maintenance_rule",
        "维修要求": "maintenance_rule",
        "样机维修": "maintenance_rule",
        "维修": "maintenance_rule",
        "maintenance_rule": "maintenance_rule",
        "审核规则": "audit_policy",
        "自动审核": "audit_policy",
        "人工复核": "audit_policy",
        "复核规则": "audit_policy",
        "audit_policy": "audit_policy",
        "交付进度": "delivery_progress",
        "部署进度": "delivery_progress",
        "采购状态": "procurement_status",
        "采购": "procurement_status",
    }

    _V11_SCOPE_SYNONYMS = {
        "生产环境": "production",
        "生产": "production",
        "线上环境": "production",
        "线上": "production",
        "production": "production",
        "prod": "production",
        "测试环境": "testing",
        "测试": "testing",
        "testing": "testing",
        "test": "testing",
        "预发环境": "staging",
        "预发": "staging",
        "staging": "staging",
        "general": "",
        "all_groups": "",
        "全组": "",
        "全量": "",
        "全局": "",
        "默认": "",
    }

    @staticmethod
    def _memory_evolution_enabled():
        evo = BusinessMemory._load_evolution_module()
        if evo is not None and hasattr(evo, "is_evolution_enabled"):
            return bool(evo.is_evolution_enabled())
        return is_memory_evolution_v2_enabled()

    @staticmethod
    def _load_evolution_module():
        try:
            from live import memory_evolution
            return memory_evolution
        except ImportError:
            return None

    @staticmethod
    def _iso_from_ts(ts=None):
        stamp = time.time() if ts is None else float(ts)
        return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")

    @staticmethod
    def _ts_from_iso(value):
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip()
        if not text:
            return None
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return datetime.fromisoformat(text + "T00:00:00").astimezone().timestamp()
            norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.timestamp()
        except ValueError:
            return None

    @staticmethod
    def _date_prefix(value, fallback=None):
        if isinstance(value, str):
            stripped = value.strip()
            if len(stripped) >= 10 and stripped[4] == "-" and stripped[7] == "-":
                return stripped[:10]
        return fallback

    def _normalize_aspect_slot(self, raw_aspect, *, existing_keys=()):
        cleaned = folded(str(raw_aspect or "")).strip()
        if not cleaned:
            return "general"
        if not existing_keys:
            cached = self._aspect_norm_cache.get(cleaned)
            if cached is not None:
                return cached
        evo = self._load_evolution_module()
        result = None
        if evo is not None and hasattr(evo, "normalize_aspect_key"):
            try:
                norm = evo.normalize_aspect_key(raw_aspect, existing_keys=tuple(existing_keys))
                if isinstance(norm, str) and norm.strip():
                    result = norm.strip()
            except (TypeError, ValueError):
                try:
                    norm = evo.normalize_aspect_key(raw_aspect)
                    if isinstance(norm, str) and norm.strip():
                        result = norm.strip()
                except Exception:
                    pass
        if result is None:
            for existing in existing_keys:
                ex_clean = folded(str(existing or "")).strip()
                if ex_clean and (ex_clean == cleaned or self._V11_ASPECT_SYNONYMS.get(ex_clean) == self._V11_ASPECT_SYNONYMS.get(cleaned) and cleaned in self._V11_ASPECT_SYNONYMS):
                    result = str(existing).strip()
                    break
        if result is None:
            if cleaned in self._V11_ASPECT_SYNONYMS:
                result = self._V11_ASPECT_SYNONYMS[cleaned]
            else:
                for phrase, target in self._V11_ASPECT_SYNONYMS.items():
                    if len(phrase) >= 2 and phrase in cleaned:
                        result = target
                        break
        if result is None:
            result = _canonical(cleaned) or "general"
        if not existing_keys:
            if len(self._aspect_norm_cache) >= 1024:
                self._aspect_norm_cache.clear()
            self._aspect_norm_cache[cleaned] = result
        return result

    @classmethod
    def _normalize_scope_slot(cls, raw_scope):
        cleaned = folded(str(raw_scope or "")).strip()
        if not cleaned:
            return ""
        if cleaned in cls._V11_SCOPE_SYNONYMS:
            return cls._V11_SCOPE_SYNONYMS[cleaned]
        for phrase, target in cls._V11_SCOPE_SYNONYMS.items():
            if len(phrase) >= 2 and cleaned == phrase:
                return target
        return _claim_text(cleaned)

    @classmethod
    def _normalize_entity_root(cls, subject_or_initiative):
        raw = folded(str(subject_or_initiative or "")).strip()
        if not raw:
            return "unassigned"
        # Strip trailing environment/equipment suffixes so "星桥生产服务器" / "星桥项目" / "星桥" align on initiative root.
        stripped = re.sub(
            r"(?:项目|工程|系统|平台)?(?:生产环境|测试环境|预发环境|线上环境|生产|测试|线上)?(?:裸金属服务器|服务器|主机|设备|集群|网关)?$",
            "",
            raw,
        ).strip()
        base = stripped if len(stripped) >= 2 else raw
        return _canonical(base) or _canonical(raw) or "unassigned"

    def _canonical_issue_slot(self, *, issue_id=None, initiative=None, subject=None, aspect_key=None):
        aspect = self._normalize_aspect_slot(aspect_key)
        raw_base = str(initiative or subject or "").strip()
        if raw_base and ":" in raw_base:
            left, right = raw_base.rsplit(":", 1)
            if left and (right == aspect or self._normalize_aspect_slot(right) == aspect):
                raw_base = left
        entity = self._normalize_entity_root(raw_base)
        if entity != "unassigned":
            return f"{entity}:{aspect}"
        if issue_id:
            raw_id = folded(str(issue_id)).strip()
            if raw_id.endswith(":" + aspect):
                return raw_id
            return f"issue:{raw_id}:{aspect}"
        return f"unassigned:{aspect}"

    @staticmethod
    def _has_v31_records(db, project):
        prefix, upper = project + ":", project + ";"
        row = db.execute(
            """SELECT 1 FROM records
               WHERE kind IN ('wb_memory_fact', 'wb_memory_control')
                 AND id >= ? AND id < ?
               LIMIT 1""",
            (prefix, upper),
        ).fetchone()
        return row is not None

    def _is_restore_fenced(self, db, project):
        marker = self._read(db, _CONTROL, f"{project}:restore_fence")
        return bool(marker and marker.get("fenced"))

    def set_restore_unverified_fence(self, principal_or_project, fenced, *, reason="unverified_post_backup_forget"):
        """Fence restored backup state when subsequent forgets/revocations cannot be verified (V3.1 §11.3 / M39)."""
        with self.store.transaction() as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            key = f"{project}:restore_fence"
            if fenced:
                self.store._put(db, _CONTROL, key, {
                    "kind": "restore_fence",
                    "project_id": project,
                    "fenced": True,
                    "reason": reason,
                    "updated_at": time.time(),
                })
            else:
                self._delete(db, _CONTROL, key)
            self._invalidate_project_issue_caches(db, project)

    def _retired_controls(self, db, project):
        prefix = f"{project}:retired:"
        upper = f"{project}:retired;"
        out = {}
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ):
            doc = json.loads(raw)
            target_id = doc.get("target_id") or row_id[len(prefix):]
            out[target_id] = doc
        return out

    def _slot_issue_key_for_v11_fact(self, fact):
        raw_iid = str((fact or {}).get("issue_id") or "").strip()
        if raw_iid:
            return raw_iid
        return self._canonical_issue_slot(
            issue_id=None,
            initiative=(fact or {}).get("initiative"),
            subject=(fact or {}).get("subject"),
            aspect_key=(fact or {}).get("aspect_key"),
        )

    @staticmethod
    def _deref_v11_lifecycle_chain(target_id, facts_by_id):
        """Follow suspend/resume/revoke modifier chains back to the root decision without looping on cycles."""
        chain = []
        cur = target_id
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            doc = facts_by_id.get(cur)
            if not isinstance(doc, dict):
                break
            nxt = None
            for ch in doc.get("changes") or ():
                if ch.get("relation") in {"suspend", "resume", "revoke"} and ch.get("target"):
                    nxt = ch["target"]
                    break
            if not nxt:
                break
            cur = nxt
        return chain

    @staticmethod
    def _bump_bm_epoch(db):
        db.execute("UPDATE wb_business_memory_epoch SET token=lower(hex(randomblob(8))) WHERE id=1")

    def _invalidate_project_issue_caches(self, db, project):
        prefix, upper = project + ":", project + ";"
        rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_ISSUE, prefix, upper),
        ).fetchall()
        for row_id, raw in rows:
            doc = json.loads(raw)
            if doc.get("cached_views"):
                doc["cached_views"] = {}
                doc["revision"] = int(doc.get("revision") or 0) + 1
                doc["updated_at"] = time.time()
                self.store._put(db, _ISSUE, row_id, doc)
        self._bump_bm_epoch(db)
        self._clear_v31_lookup_cache()

    def _reconcile_v31_restrictions_on_init(self, db):
        """Re-apply retirement & tombstone restrictions across projects on startup or restore (M23 / M37 / M39)."""
        projects = {
            row_id.split(":", 1)[0]
            for (row_id,) in db.execute(
                "SELECT id FROM records WHERE kind IN ('wb_memory_control', 'wb_business_memory_forgotten', 'wb_memory_fact_job') AND instr(id, ':') > 1"
            ).fetchall()
        }
        for project in projects:
            self._reconcile_project_restrictions_in(db, project)

    def _reconcile_project_restrictions_in(self, db, project):
        retired_map = self._retired_controls(db, project)
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        forgotten_entry_ids = {
            t.get("entry_id")
            for t in tombstones
            if t.get("entry_id") and not t.get("allowed_meeting")
            and not str(t.get("retirement_only", ""))
        }
        today = _today()
        # 1) Re-apply retirements & full-forget tombstones onto restored v10 cards.
        for entry in self._project_rows(db, _ENTRY, project):
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            eid = entry["id"]
            marker = retired_map.get(eid)
            if marker and marker.get("relation") == "forget" or eid in forgotten_entry_ids and entry.get("status") != "forgotten" and not (marker and marker.get("relation") in {"replace", "revoke", "suspend"}):
                if entry.get("status") != "forgotten" or entry.get("text"):
                    db.execute("PRAGMA secure_delete=ON")
                    self._revise(
                        db, project, entry,
                        text="", aliases=[], groups=[], subject="", key="", scope="",
                        pinned=False, status="forgotten",
                    )
                continue
            if marker:
                rel = marker.get("relation")
                eff_on = marker.get("effective_on") or today
                by_id = marker.get("retired_by")
                if rel in {"revoke", "suspend"} and entry.get("status") == "active":
                    self._revise(
                        db, project, entry,
                        status="disabled",
                        superseded_on=entry.get("superseded_on") or eff_on,
                        superseded_by=entry.get("superseded_by") or by_id,
                    )
                elif rel == "replace" and (
                    not entry.get("superseded_on") or entry["superseded_on"] > eff_on
                ):
                    self._revise(
                        db, project, entry,
                        superseded_on=eff_on,
                        superseded_by=entry.get("superseded_by") or by_id,
                    )
                    if eff_on <= today:
                        db.execute(
                            "DELETE FROM wb_business_memory_terms WHERE project=? AND entry_id=?",
                            (project, eid),
                        )
        # 2) Re-apply retirements & source exclusions onto restored v11 facts.
        prefix, upper = project + ":", project + ";"
        excluded_mids = {
            row_id[len(prefix):]
            for row_id, raw in db.execute(
                "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                (_SOURCE, prefix, upper),
            )
            if json.loads(raw).get("excluded")
        }
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_FACT, prefix, upper),
        ).fetchall():
            fact = json.loads(raw)
            fid = fact.get("id")
            mid = fact.get("meeting_id")
            marker = retired_map.get(fid)
            if mid and mid in excluded_mids:
                db.execute("PRAGMA secure_delete=ON")
                self._delete(db, _FACT, row_id)
                continue
            if marker and marker.get("relation") == "forget":
                if fact.get("status") != "forgotten" or fact.get("value") or fact.get("text"):
                    db.execute("PRAGMA secure_delete=ON")
                    self._wipe_v11_fact_in(db, project, fact)
                continue
            if marker and marker.get("relation") in {"revoke", "suspend"} and fact.get("status") == "active":
                fact["status"] = "disabled"
                fact["retired_by"] = marker.get("retired_by")
                fact["version"] = int(fact.get("version") or 1) + 1
                self.store._put(db, _FACT, row_id, fact)
        # 3) Freeze mismatched-recipient or outcome_unknown jobs on restore (never auto-resend).
        config = self._config(db, project)
        active_rid = config.get("recipient_id") or ""
        for kind in (_JOB, _FACT_JOB):
            for row_id, raw in db.execute(
                "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                (kind, prefix, upper),
            ).fetchall():
                job = json.loads(raw)
                status = job.get("status")
                if status not in {"queued", "running", "paused"}:
                    continue
                if not config.get("enabled") or not active_rid or job.get("recipient_id") != active_rid:
                    err = "outcome_unknown" if (status == "running" and job.get("dispatched")) else job.get("error")
                    job.update(
                        status="failed" if err else "paused",
                        error=err,
                        lease="",
                        dispatched=False,
                    )
                    if kind == _FACT_JOB and err == "outcome_unknown":
                        job["dispatch_state"] = "outcome_unknown"
                    self.store._put(db, kind, row_id, job)

    def reconcile_restored_state(self, principal_or_project, *, unverified_post_backup_forgets=False):
        """Public restore reconciliation entrypoint for M39 backup recovery verification."""
        with self.store.transaction() as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            if unverified_post_backup_forgets:
                self.store._put(db, _CONTROL, f"{project}:restore_fence", {
                    "kind": "restore_fence",
                    "project_id": project,
                    "fenced": True,
                    "reason": "unverified_post_backup_forget",
                    "updated_at": time.time(),
                })
            self._reconcile_project_restrictions_in(db, project)
            self._recover_fact_jobs(db, project_filter=project)
            self._invalidate_project_issue_caches(db, project)

    # ------------------------------------------------------------------
    # Independent wb_memory_fact_job lifecycle (F1 / §10.1–10.2 / M38 / M50)
    # ------------------------------------------------------------------

    def _recover_fact_jobs(self, db, *, project_filter=None):
        evo_on = self._memory_evolution_enabled()
        sql = "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.status') IN ('running','queued')"
        params = [_FACT_JOB]
        if project_filter:
            sql += " AND id>=? AND id<?"
            params.extend([project_filter + ":", project_filter + ";"])
        for key, raw in db.execute(sql, params).fetchall():
            job = json.loads(raw)
            project = key.split(":", 1)[0]
            config = self._config(db, project)
            if job.get("status") == "running":
                if job.get("dispatched") or job.get("dispatch_state") == "dispatched":
                    # External handoff outcome is unknown after crash/restart: stop resend.
                    job.update(
                        status="failed",
                        error="outcome_unknown",
                        dispatch_state="outcome_unknown",
                        lease="",
                        dispatched=False,
                        updated_at=time.time(),
                    )
                    self.store._put(db, _FACT_JOB, key, job)
                else:
                    can_queue = (
                        evo_on
                        and config.get("enabled")
                        and not config.get("learning_paused")
                        and job.get("recipient_id") == config.get("recipient_id")
                    )
                    job.update(
                        status="queued" if can_queue else "paused",
                        dispatch_state="unsent",
                        lease="",
                        dispatched=False,
                        updated_at=time.time(),
                    )
                    self.store._put(db, _FACT_JOB, key, job)
            elif job.get("status") == "queued" and not evo_on:
                job.update(status="paused", lease="", dispatched=False, updated_at=time.time())
                self.store._put(db, _FACT_JOB, key, job)

    def _cancel_fact_job(self, db, project, meeting_id, *, error=None):
        key = _entry_key(project, meeting_id)
        job = self._read(db, _FACT_JOB, key)
        if not job or job.get("status") not in {"queued", "running", "paused"}:
            return
        if error is None and job.get("status") == "running" and (
            job.get("dispatched") or job.get("dispatch_state") == "dispatched"
        ):
            error = "outcome_unknown"
        job.update(
            status="failed" if error else "cancelled",
            error=error,
            dispatch_state="outcome_unknown" if error == "outcome_unknown" else job.get("dispatch_state", "unsent"),
            lease="",
            dispatched=False,
            updated_at=time.time(),
        )
        self.store._put(db, _FACT_JOB, key, job)

    def _reconcile_fact_jobs_on_configure(self, db, project, config, *, enabled):
        evo_on = self._memory_evolution_enabled()
        assist_on = bool(enabled and config.get("cross_meeting_assist", True) and evo_on)
        for job in self._project_rows(db, _FACT_JOB, project):
            mid = job.get("meeting_id")
            if not mid:
                continue
            key = _entry_key(project, mid)
            if job.get("recipient_id") != config.get("recipient_id"):
                self._cancel_fact_job(db, project, mid)
            elif job.get("status") == "running" and (job.get("dispatched") or job.get("dispatch_state") == "dispatched"):
                self._cancel_fact_job(db, project, mid, error="outcome_unknown")
            elif job.get("status") in {"queued", "running", "paused"}:
                resume = bool(assist_on and not config.get("learning_paused"))
                job.update(
                    epoch=config["epoch"],
                    status="queued" if resume else "paused",
                    lease="",
                    dispatched=False,
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)

    def _control_fact_jobs(self, db, project, config, recipient_id, *, action, paused, now):
        evo_on = self._memory_evolution_enabled()
        for job in self._project_rows(db, _FACT_JOB, project):
            if job.get("recipient_id") != recipient_id:
                continue
            mid = job["meeting_id"]
            key = _entry_key(project, mid)
            if paused:
                if job["status"] == "queued" or (job["status"] == "running" and not job.get("dispatched")):
                    job.update(
                        status="paused", paused_by_user=True, lease="", dispatched=False, updated_at=now,
                    )
                    self.store._put(db, _FACT_JOB, key, job)
                elif action == "stop" and job["status"] == "running" and job.get("dispatched"):
                    self._cancel_fact_job(db, project, mid, error="outcome_unknown")
            elif job["status"] == "paused" and job.get("paused_by_user") and evo_on:
                job.pop("paused_by_user", None)
                job.update(status="queued", lease="", dispatched=False, after=now, updated_at=now)
                self.store._put(db, _FACT_JOB, key, job)

    @staticmethod
    def _fact_job_idempotency_key(project, mid, input_rev, purpose, recipient_id, epoch, chapter_index=0):
        return _token(json.dumps([
            "v11_fact_job", project, mid, input_rev, purpose, recipient_id, epoch,
            V11_REVIEW_PIPELINE, V11_SCHEMA_VERSION, chapter_index,
        ], sort_keys=True))

    def schedule_fact_job(self, principal_or_db, meeting_or_id, *, explicit=False,
                          purpose="post_meeting_fact_extract", force_retry_unknown=False):
        """Schedule an isolated wb_memory_fact_job (never touching wb_business_memory_job)."""
        require(self._memory_evolution_enabled(), "跨会事项演进当前已通过应急开关停用", 409)
        if isinstance(principal_or_db, sqlite3.Connection):
            return self._schedule_fact_job_in(
                principal_or_db, meeting_or_id, explicit=explicit,
                purpose=purpose, force_retry_unknown=force_retry_unknown,
            )
        with self.store.transaction() as db:
            project = self._owner(db, principal_or_db)
            mid = meeting_or_id["id"] if isinstance(meeting_or_id, dict) else str(meeting_or_id)
            meeting = self._meeting(db, project, mid)
            require(meeting and meeting["state"] == "ended" and meeting.get("mode") != "demo",
                    "只可为已结束的正式会议创建事项提炼任务", 409)
            return self._schedule_fact_job_in(
                db, meeting, explicit=explicit, purpose=purpose, force_retry_unknown=force_retry_unknown,
            )

    def _schedule_fact_job_in(self, db, meeting, *, explicit=False,
                              purpose="post_meeting_fact_extract", force_retry_unknown=False):
        if not self._memory_evolution_enabled() or not meeting or meeting["state"] != "ended" or meeting.get("mode") == "demo":
            return None
        if self.wb._is_meeting_local_only_active(meeting) or self.wb._has_unapproved_local_only_segments(meeting):
            return None
        project, mid = meeting["project_id"], meeting["id"]
        config = self._config(db, project)
        if not config.get("enabled") or not config.get("recipient_id"):
            return None
        if not explicit:
            eff_caps = self._effective_v31_capabilities(config)
            if not config.get("cross_meeting_assist") or not eff_caps.get("post_meeting_extract"):
                return None
        key = _entry_key(project, mid)
        source = self._read(db, _SOURCE, key)
        if source and (source.get("excluded") or source.get("reopen_id")):
            return None
        if not self._source_allowed(source, config, meeting):
            if not explicit:
                return None
            source = self._authorize_source(db, key, meeting, config, automatic=False)
        input_rev = self._snapshot(db, meeting)
        if not input_rev["total"]:
            return None
        existing = self._read(db, _FACT_JOB, key)
        idem = self._fact_job_idempotency_key(
            project, mid, input_rev, purpose, config["recipient_id"], config["epoch"], 0,
        )
        if existing:
            if (existing.get("dispatch_state") == "outcome_unknown"
                    and existing.get("recipient_id") == config["recipient_id"]
                    and not force_retry_unknown):
                if explicit:
                    raise LiveError("上次外部处理结果未知，请确认核对后再手动重发", 409)
                return existing
            if existing.get("idempotency_key") == idem and existing.get("status") in {"done", "queued", "running"}:
                return existing
            if existing.get("status") == "running" and existing.get("dispatched"):
                return existing
        now = time.time()
        next_status = "paused" if (config.get("learning_paused") and not explicit) else "queued"
        job = {
            "id": key,
            "project_id": project,
            "meeting_id": mid,
            "input_revision": input_rev,
            "purpose": purpose,
            "recipient_id": config["recipient_id"],
            "epoch": config["epoch"],
            "grant_id": source["grant_id"],
            "writer_pipeline": V11_REVIEW_PIPELINE,
            "review_pipeline": V11_REVIEW_PIPELINE,
            "learning_revision": V11_REVIEW_PIPELINE,
            "schema_version": V11_SCHEMA_VERSION,
            "status": next_status,
            "dispatch_state": "unsent",
            "dispatched": False,
            "lease": "",
            "deadline": 0,
            "chapter_ranges": [],
            "chapter_index": 0,
            "chapter_drafts": [],
            "context_mapping": {},
            "completed_keys": list((existing or {}).get("completed_keys", ())),
            "explicit": bool(explicit),
            "error": None,
            "idempotency_key": idem,
            "after": now,
            "created_at": now,
            "updated_at": now,
        }
        if next_status == "paused":
            job["paused_by_user"] = True
        self.store._put(db, _FACT_JOB, key, job)
        return job

    @staticmethod
    def _normalize_v11_unit(raw_unit, value_text=""):
        u = str(raw_unit or "").strip()
        v = str(value_text or "")
        if u in {"", "count", "equipment_count", "server_count"}:
            for tok in ("万元", "毫克每升", "微克每升", "克每升", "小时", "毫秒", "节点", "台", "套", "个", "元", "%", "天", "周", "月", "秒"):
                if tok in v:
                    return tok
            return "" if u in {"count", "equipment_count", "server_count"} else u
        return u

    def _resolve_meeting_segment_in(self, db, mid, sid):
        if not mid or not sid:
            return None
        direct = self._segment(db, mid, sid)
        if direct is not None:
            return direct
        suffix = ":" + str(sid)
        for seg in self._ordered_segments(db, mid):
            if seg.get("segment_id") == sid or str(seg.get("segment_id") or "").endswith(suffix):
                return seg
        return None
    @staticmethod
    def _extract_recipient_id(recipient):
        if isinstance(recipient, dict):
            return str(recipient.get("recipient_id") or "")
        return str(recipient or "")

    @staticmethod
    def _partition_v11_chapters(segments):
        total_chars = sum(len(s.get("text") or "") for s in segments)
        if total_chars <= _MAX_INPUT_CHARS or len(segments) <= 1:
            return []
        ranges = []
        start = 0
        acc = 0
        for idx, seg in enumerate(segments):
            slen = len(seg.get("text") or "")
            if idx > start and acc + slen > CHAPTER_CHARS:
                ranges.append([start, idx])
                start = idx
                acc = 0
            acc += slen
        if start < len(segments):
            ranges.append([start, len(segments)])
        return ranges if len(ranges) > 1 else []

    def claim_fact_job(self, actor, recipient):
        """Claim a queued wb_memory_fact_job after re-verifying four-point authorization (§09.4)."""
        if not self._memory_evolution_enabled():
            return None
        recipient_id = self._extract_recipient_id(recipient)
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            config = self._config(db, project)
            if not self._active(config, recipient_id) or config.get("learning_paused") or self._learning_blocked(db):
                return None
            eff_caps = self._effective_v31_capabilities(config)
            now = time.time()
            prefix, upper = project + ":", project + ";"
            rows = [
                json.loads(raw)
                for _, raw in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<? AND json_extract(data,'$.status') IN ('queued','running')",
                    (_FACT_JOB, prefix, upper),
                ).fetchall()
            ]
            for job in sorted(rows, key=lambda r: (r.get("created_at", 0), r.get("meeting_id", ""))):
                mid = job["meeting_id"]
                key = _entry_key(project, mid)
                if job["status"] == "running":
                    if job.get("deadline", 0) <= now:
                        if job.get("dispatched") or job.get("dispatch_state") == "dispatched":
                            self._cancel_fact_job(db, project, mid, error="outcome_unknown")
                        else:
                            job.update(status="queued", lease="", updated_at=now)
                            self.store._put(db, _FACT_JOB, key, job)
                    continue
                if job.get("after", 0) > now:
                    continue
                if not job.get("explicit") and (
                    not config.get("cross_meeting_assist") or not eff_caps.get("post_meeting_extract")
                ):
                    job.update(status="paused", lease="", dispatched=False, updated_at=now)
                    self.store._put(db, _FACT_JOB, key, job)
                    continue
                meeting = self._meeting(db, project, mid)
                source = self._read(db, _SOURCE, key)
                if (job.get("recipient_id") != config.get("recipient_id")
                        or job.get("epoch") != config.get("epoch")
                        or not self._source_allowed(source, config, meeting)
                        or self.wb._is_meeting_local_only_active(meeting)
                        or self.wb._has_unapproved_local_only_segments(meeting)
                        or source.get("grant_id") != job.get("grant_id")
                        or self._snapshot(db, meeting) != job.get("input_revision")):
                    self._cancel_fact_job(db, project, mid)
                    continue
                raw_ordered = self._ordered_segments(db, mid)
                ordered = [
                    {**seg, "id": idx}
                    for idx, seg in enumerate(raw_ordered, 1)
                    if not self.wb._is_local_only_restricted_segment(meeting, seg)
                ]
                if not ordered:
                    self._cancel_fact_job(db, project, mid)
                    continue
                chapter_ranges = job.get("chapter_ranges") or []
                if not chapter_ranges:
                    chapter_ranges = self._partition_v11_chapters(ordered)
                    job["chapter_ranges"] = chapter_ranges
                    job["chapter_index"] = int(job.get("chapter_index") or 0)
                chapter_idx = int(job.get("chapter_index") or 0)
                if chapter_ranges and chapter_idx < len(chapter_ranges):
                    c_start, c_end = chapter_ranges[chapter_idx]
                    phase = "chapter_extract"
                    seg_slice = ordered[c_start:c_end]
                    before_slice = ordered[max(0, c_start - 2):c_start]
                    after_slice = ordered[c_end:min(len(ordered), c_end + 2)]
                    would_split = True
                else:
                    phase = "direct_extract"
                    seg_slice = ordered
                    before_slice = []
                    after_slice = []
                    would_split = False
                lease = uuid4().hex
                catalog_list, context_map = self._build_job_context_in(
                    db, project, meeting, seg_slice,
                    config=config, recipient_id=recipient_id,
                    would_force_chapter_split=would_split,
                )
                idem = self._fact_job_idempotency_key(
                    project, mid, job["input_revision"], job.get("purpose", "post_meeting_fact_extract"),
                    recipient_id, config["epoch"], chapter_idx,
                )
                job.update(
                    status="running",
                    lease=lease,
                    dispatched=False,
                    dispatch_state="unsent",
                    deadline=now + _LEASE_SECONDS,
                    context_mapping=context_map,
                    idempotency_key=idem,
                    updated_at=now,
                )
                self.store._put(db, _FACT_JOB, key, job)
                m_occ = meeting.get("occurred_at")
                m_date = self._date_prefix(m_occ, _today(meeting.get("created_at")))
                return {
                    "job_id": key,
                    "meeting_id": mid,
                    "meeting_date": m_date,
                    "occurred_at": m_occ,
                    "time_source": meeting.get("time_source") or (
                        "import_clock" if meeting.get("input_kind") == "audio_file" else "session_clock"
                    ),
                    "time_trusted": bool(
                        meeting.get("time_trusted", meeting.get("input_kind") != "audio_file" and m_occ is not None)
                    ),
                    "time_precision": meeting.get("time_precision") or ("unknown" if m_occ is None else "second"),
                    "single_track_or_import": bool(meeting.get("input_kind") == "audio_file"),
                    "project_id": project,
                    "recipient_id": recipient_id,
                    "lease": lease,
                    "phase": phase,
                    "chapter_index": chapter_idx,
                    "chapter_total": len(chapter_ranges),
                    "segments": seg_slice,
                    "before": before_slice,
                    "after": after_slice,
                    "catalog": list(catalog_list or ()),
                    "catalog_ref_map": dict(context_map),
                    "auth_epoch": config["epoch"],
                    "idempotency_key": idem,
                    "input_revision": job["input_revision"],
                    "context": catalog_list or None,
                }
            return None

    def check_fact_work(self, actor, work, recipient_id, *, dispatch=False, request_timeout=None):
        """Re-verify lease, recipient, epoch, local-only fence, and live-meeting yield before/at wire send (§09.4)."""
        require(self._memory_evolution_enabled(), "跨会事项演进已停用，拒绝外发", 409)
        rid = self._extract_recipient_id(recipient_id)
        meeting_id = work["meeting_id"] if isinstance(work, dict) else str(work)
        lease = work.get("lease", "") if isinstance(work, dict) else ""
        expected_epoch = work.get("auth_epoch") if isinstance(work, dict) else None
        paused_for_live = False
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            config = self._config(db, project)
            key = _entry_key(project, meeting_id)
            job = self._read(db, _FACT_JOB, key)
            meeting = self._meeting(db, project, meeting_id)
            source = self._read(db, _SOURCE, key)
            require(
                job and job.get("status") == "running" and job.get("lease") == lease,
                "事项提炼租约已失效",
                409,
            )
            if self._learning_blocked(db) and not job.get("dispatched"):
                job.update(status="queued", lease="", dispatched=False, dispatch_state="unsent", updated_at=time.time())
                self.store._put(db, _FACT_JOB, key, job)
                paused_for_live = True
            else:
                eff_caps = self._effective_v31_capabilities(config)
                allowed_now = (
                    self._active(config, rid)
                    and (job.get("explicit") or (config.get("cross_meeting_assist") and eff_caps.get("post_meeting_extract")))
                    and job.get("recipient_id") == config.get("recipient_id") == rid
                    and job.get("epoch") == config.get("epoch")
                    and (expected_epoch is None or expected_epoch == config.get("epoch"))
                    and self._source_allowed(source, config, meeting)
                    and not self.wb._is_meeting_local_only_active(meeting)
                    and not self.wb._has_unapproved_local_only_segments(meeting)
                    and source.get("grant_id") == job.get("grant_id")
                    and self._snapshot(db, meeting) == job.get("input_revision")
                )
                if not allowed_now:
                    self._cancel_fact_job(
                        db, project, meeting_id,
                        error="outcome_unknown" if job.get("dispatched") else None,
                    )
                    raise LiveError("事项提炼授权或依据已变更，已阻止外发", 409)
                if dispatch:
                    extra_s = max(float(_LEASE_SECONDS), float(request_timeout or 0) + 30.0)
                    job.update(
                        dispatched=True,
                        dispatch_state="dispatched",
                        deadline=time.time() + extra_s,
                        updated_at=time.time(),
                    )
                    self.store._put(db, _FACT_JOB, key, job)
        if paused_for_live:
            raise LearningPaused("会议进行中，已暂停后台事项提炼", 409)
        return True

    def mark_fact_job_dispatched(self, actor, meeting_id, lease, recipient_id):
        """Pre-dispatch handoff fence (§09.4): backward-compatible wrapper over check_fact_work(dispatch=True)."""
        return self.check_fact_work(
            actor,
            {"meeting_id": meeting_id, "lease": lease},
            recipient_id,
            dispatch=True,
        )

    def finish_fact_job(self, actor, meeting_id, lease, recipient_id, *,
                        parsed_facts=None, catalog_ref_map=None, error=None, issues=(),
                        facts=None, raw_payload=None):
        """Commit extracted v11 facts or record failure/outcome_unknown with idempotent replay protection."""
        rid = self._extract_recipient_id(recipient_id)
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            key = _entry_key(project, meeting_id)
            job = self._read(db, _FACT_JOB, key)
            if not job:
                return {"status": "missing"}
            idem = job.get("idempotency_key")
            if idem and idem in job.get("completed_keys", ()) and error is None:
                return {"status": "duplicate_ignored", "published": job.get("published_count", 0)}
            if job.get("status") != "running" or job.get("lease") != lease:
                return {"status": "stale_lease"}
            config = self._config(db, project)
            meeting = self._meeting(db, project, meeting_id)
            source = self._read(db, _SOURCE, key)
            eff_caps = self._effective_v31_capabilities(config)
            still_valid = (
                self._memory_evolution_enabled()
                and self._active(config, rid)
                and (job.get("explicit") or (config.get("cross_meeting_assist") and eff_caps.get("post_meeting_extract")))
                and job.get("recipient_id") == config.get("recipient_id") == rid
                and job.get("epoch") == config.get("epoch")
                and self._source_allowed(source, config, meeting)
                and not self.wb._is_meeting_local_only_active(meeting)
                and not self.wb._has_unapproved_local_only_segments(meeting)
                and source.get("grant_id") == job.get("grant_id")
                and self._snapshot(db, meeting) == job.get("input_revision")
            )
            if not still_valid:
                self._cancel_fact_job(
                    db, project, meeting_id,
                    error="outcome_unknown" if (error == "outcome_unknown" or job.get("dispatched")) else None,
                )
                return {"status": "cancelled"}
            if error:
                is_unknown = error in {"outcome_unknown", "interrupted", "stopped"} or (
                    bool(job.get("dispatched")) and error in {"timeout", "network_unknown"}
                )
                job.update(
                    status="failed",
                    error="outcome_unknown" if is_unknown else str(error),
                    dispatch_state="outcome_unknown" if is_unknown else "unsent",
                    failure_issues=[str(x) for x in (issues or ())][:12],
                    lease="",
                    dispatched=False,
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)
                return {"status": "failed", "error": job["error"]}
            require(job.get("dispatched"), "未登记外发回执的任务不可直接落库", 409)
            context_map = dict(job.get("context_mapping") or {})
            if isinstance(catalog_ref_map, dict):
                for ref_k, ref_val in catalog_ref_map.items():
                    if ref_k not in context_map:
                        continue
                    if hasattr(ref_val, "target_version_id"):
                        context_map[ref_k] = {
                            **context_map[ref_k],
                            "target_id": ref_val.target_version_id,
                            "aspect_key": getattr(ref_val, "aspect_key", context_map[ref_k].get("aspect_key", "")),
                            "issue_id": getattr(ref_val, "issue_id", context_map[ref_k].get("issue_id", "")),
                            "scope": getattr(ref_val, "scope", context_map[ref_k].get("scope", "")),
                        }
            # Re-verify every catalog_ref_map antecedent target still exists and matches expected version!
            verified_context_map = self._verify_context_map_in(db, project, config, context_map)

            input_facts = []
            for item in (parsed_facts if parsed_facts is not None else (facts or ())):
                if hasattr(item, "to_dict"):
                    input_facts.append(item.to_dict())
                elif isinstance(item, dict):
                    input_facts.append(dict(item))
            evo = self._load_evolution_module()
            if raw_payload is not None and evo is not None and hasattr(evo, "parse_v11_candidates"):
                ordered = [
                    seg for seg in self._ordered_segments(db, meeting_id)
                    if not self.wb._is_local_only_restricted_segment(meeting, seg)
                ]
                seg_map = {idx: seg for idx, seg in enumerate(ordered, 1)}
                bindings = {}
                if hasattr(evo, "ContextTargetBinding"):
                    for ref_k, info in verified_context_map.items():
                        bindings[ref_k] = evo.ContextTargetBinding(
                            local_ref=ref_k,
                            issue_id=info.get("issue_id", ""),
                            target_version_id=info["target_id"],
                            aspect_key=info.get("aspect_key", ""),
                            scope=info.get("scope", ""),
                            grant_epoch=1,
                        )
                existing_keys = [
                    f.get("aspect_key") for f in self._project_rows(db, _FACT, project)
                    if isinstance(f, dict) and f.get("aspect_key")
                ]
                outcomes = evo.parse_v11_candidates(
                    raw_payload,
                    seg_map,
                    project_id=project,
                    meeting_id=meeting_id,
                    source_root=(meeting.get("audio_import") or {}).get("audio_digest") or meeting_id,
                    context_map=bindings or None,
                    existing_aspect_keys=existing_keys,
                    occurred_at=meeting.get("occurred_at"),
                    time_source=meeting.get("time_source") or "session_clock",
                    time_precision=meeting.get("time_precision") or "second",
                    time_trusted=bool(meeting.get("time_trusted", meeting.get("input_kind") != "audio_file")),
                    single_track_or_import=bool(meeting.get("input_kind") == "audio_file"),
                    recipient_id=rid,
                    grant_id=source["grant_id"],
                )
                for outcome in outcomes:
                    if getattr(outcome, "fact", None) is not None:
                        input_facts.append(outcome.fact.to_dict())
            else:
                input_facts = self._resolve_context_targets(input_facts, verified_context_map)

            chapter_ranges = job.get("chapter_ranges") or []
            chapter_idx = int(job.get("chapter_index") or 0)
            completed = list(dict.fromkeys([*job.get("completed_keys", ()), idem]))
            if chapter_ranges and chapter_idx + 1 < len(chapter_ranges):
                drafts = list(job.get("chapter_drafts") or [])
                drafts.extend(input_facts)
                next_idx = chapter_idx + 1
                next_idem = self._fact_job_idempotency_key(
                    project, meeting_id, job["input_revision"], job.get("purpose", "post_meeting_fact_extract"),
                    rid, config["epoch"], next_idx,
                )
                job.update(
                    status="queued",
                    dispatch_state="unsent",
                    dispatched=False,
                    lease="",
                    chapter_index=next_idx,
                    chapter_drafts=drafts,
                    completed_keys=completed[-16:],
                    idempotency_key=next_idem,
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)
                return {
                    "status": "chapter_saved",
                    "chapter_index": next_idx,
                    "chapter_total": len(chapter_ranges),
                }

            if chapter_ranges and job.get("chapter_drafts"):
                input_facts = [*job["chapter_drafts"], *input_facts]
            ingested = self._ingest_v11_facts_in(
                db, project, meeting, source, input_facts,
                recipient_id=rid,
            )
            job.update(
                status="done",
                error=None,
                dispatch_state="completed",
                dispatched=False,
                lease="",
                chapter_drafts=[],
                context_mapping={},
                completed_keys=completed[-16:],
                published_count=len(ingested["accepted"]),
                diagnostics={
                    **ingested["diagnostics"],
                    **({"runtime_issues": [str(x) for x in issues][:12]} if issues else {}),
                },
                updated_at=time.time(),
            )
            self.store._put(db, _FACT_JOB, key, job)
            return {"status": "done", "published": len(ingested["accepted"]), "facts": ingested["accepted"]}

    def _verify_context_map_in(self, db, project, config, context_map):
        if not context_map:
            return {}
        v10_active = {a["id"]: a for a in self.list_v10_antecedents(db, project, config=config, artifact=True)}
        v11_active = {f["id"]: f for f in self._valid_project_v11_facts(db, project, config, artifact=True)}
        verified = {}
        for ref_k, info in context_map.items():
            if not isinstance(info, dict) or not info.get("target_id"):
                continue
            tid = info["target_id"]
            expected_ver = info.get("version")
            if tid in v11_active:
                if expected_ver is not None and int(v11_active[tid].get("version") or 1) != int(expected_ver):
                    continue
                verified[ref_k] = info
            elif tid in v10_active:
                if expected_ver is not None and int(v10_active[tid].get("version") or 1) != int(expected_ver):
                    continue
                verified[ref_k] = info
        return verified

    @staticmethod
    def _resolve_context_targets(facts, context_map):
        resolved = []
        for raw in facts:
            item = dict(raw)
            if "changes" in item and isinstance(item["changes"], list):
                mapped_changes = []
                for ch in item["changes"]:
                    ch_copy = dict(ch)
                    target = str(ch_copy.get("target") or "").strip()
                    if context_map:
                        if target in context_map:
                            entry_info = context_map[target]
                            ch_copy["target"] = entry_info["target_id"]
                            if not ch_copy.get("aspect_key") and entry_info.get("aspect_key"):
                                ch_copy["aspect_key"] = entry_info["aspect_key"]
                        elif target and re.fullmatch(r"c\d+", target):
                            # Unknown or invalidated local catalog ref -> mark invalid for relation-level isolation!
                            ch_copy["target"] = f"__invalid_local_ref__:{target}"
                    elif target and re.fullmatch(r"c\d+", target):
                        ch_copy["target"] = f"__invalid_local_ref__:{target}"
                    mapped_changes.append(ch_copy)
                item["changes"] = mapped_changes
            resolved.append(item)
        return resolved

    def _build_job_context_in(self, db, project, meeting, ordered_segments, *, config, recipient_id,
                              would_force_chapter_split=False):
        if not config.get("cross_meeting_assist") or would_force_chapter_split:
            return [], {}
        eff_caps = self._effective_v31_capabilities(config)
        if not eff_caps.get("history_catalog"):
            return [], {}
        evo = self._load_evolution_module()
        utterance_text = " ".join(filter(None, [meeting.get("title", ""), *(s.get("text", "") for s in ordered_segments)]))
        targets, target_meta = self._build_project_lookup_targets_in(
            db, project, config, recipient_id=recipient_id, artifact=True,
        )
        neg_bindings = self._load_negative_bindings_in(db, project, evo=evo)
        if evo is not None and targets and hasattr(evo, "select_candidates") and hasattr(evo, "build_context"):
            try:
                selection = evo.select_candidates(
                    utterance_text,
                    targets,
                    project_id=project,
                    recipient_id=recipient_id,
                    negative_bindings=neg_bindings,
                    feature_key=self._opaque_feature_key(utterance_text),
                )
                ctx_res = evo.build_context(
                    selection,
                    targets,
                    project_id=project,
                    purpose="post_meeting_learning",
                    recipient_id=recipient_id,
                    meeting_learning_allowed=True,
                    history_assist_allowed=True,
                    max_bytes=V11_CONTEXT_MAX_BYTES,
                    would_force_chapter_split=would_force_chapter_split,
                )
                if ctx_res.payload and isinstance(ctx_res.payload.get("items"), list) and ctx_res.utf8_bytes <= V11_CONTEXT_MAX_BYTES:
                    mapping = {}
                    for ref_k, b in (ctx_res.local_map or {}).items():
                        meta = target_meta.get(b.target_version_id) or {}
                        mapping[ref_k] = {
                            "target_id": b.target_version_id,
                            "issue_id": b.issue_id,
                            "aspect_key": b.aspect_key,
                            "scope": b.scope,
                            "version": meta.get("version", 1),
                            "generation": meta.get("generation", "v11"),
                        }
                    return list(ctx_res.payload["items"]), mapping
                if ctx_res.rejected_reason in {
                    "mixed_initiatives", "probable_or_meeting_only_initiative", "no_exact_initiative",
                }:
                    return [], {}
            except Exception:
                pass
        # Conservative single-initiative fallback strictly <= 2048 UTF-8 bytes
        antecedents = self.list_v10_antecedents(db, project, config=config, artifact=True)
        v11_facts = self._valid_project_v11_facts(db, project, config, artifact=True)
        known_entities = {}
        for ant in antecedents:
            root = self._normalize_entity_root(ant["subject"])
            if root != "unassigned" and _has(ant["subject"][:2], utterance_text):
                known_entities.setdefault(root, []).append({
                    "target_id": ant["id"],
                    "version": ant["version"],
                    "generation": "v10",
                    "issue_id": ant["issue_slot"],
                    "subject": ant["subject"],
                    "aspect_key": ant["aspect_key"],
                    "scope": ant["scope"],
                    "value": ant["text"],
                })
        for fact in v11_facts:
            if not self._fact_has_trusted_effective_window(fact) or fact.get("modality") != "confirmed":
                continue
            label = fact.get("initiative") or fact.get("subject") or ""
            root = self._normalize_entity_root(label)
            if root != "unassigned" and label and _has(label[:2], utterance_text):
                known_entities.setdefault(root, []).append({
                    "target_id": fact["id"],
                    "version": int(fact.get("version") or 1),
                    "generation": "v11",
                    "issue_id": fact.get("issue_id", ""),
                    "subject": label,
                    "aspect_key": fact["aspect_key"],
                    "scope": fact.get("scope", ""),
                    "value": fact.get("text") or fact.get("value", ""),
                })
        if len(known_entities) != 1:
            return [], {}
        _, items = next(iter(known_entities.items()))
        catalog, mapping = [], {}
        used_bytes = 2
        for item in items[:V11_CONTEXT_MAX_CANDIDATES]:
            val = item["value"]
            if len(val) > 400:
                continue
            local_ref = f"c{len(catalog) + 1}"
            entry_payload = {
                "ref": local_ref,
                "subject": item["subject"],
                "aspect_key": item["aspect_key"],
                "scope": item["scope"],
                "summary": val,
            }
            encoded_len = len(json.dumps(entry_payload, ensure_ascii=False).encode("utf-8")) + 2
            if used_bytes + encoded_len > V11_CONTEXT_MAX_BYTES:
                continue
            catalog.append(entry_payload)
            mapping[local_ref] = {
                "target_id": item["target_id"],
                "issue_id": item.get("issue_id", ""),
                "aspect_key": item["aspect_key"],
                "scope": item["scope"],
                "version": item.get("version", 1),
                "generation": item.get("generation", "v11"),
            }
            used_bytes += encoded_len
        return catalog, mapping

    # ------------------------------------------------------------------
    # v10 Antecedent Dual-Read & Resumable Batch Migration (§11.1–11.2, M35–M37)
    # ------------------------------------------------------------------

    def list_v10_antecedents(self, db, project, *, config=None, as_of=None, artifact=False):
        """Read eligible v10 cards as read-only antecedents without mutating wb_business_memory_entry."""
        if self._is_restore_fenced(db, project):
            return []
        if config is None:
            config = self._config(db, project)
        quality_view = self._quality_trial()
        today = self._date_prefix(as_of, _today())
        retired_map = self._retired_controls(db, project)
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        memo = self._new_memo()
        raw_entries = self._project_rows(db, _ENTRY, project)
        antecedents = []
        for entry in raw_entries:
            try:
                if not isinstance(entry, dict) or not entry.get("id") or not isinstance(entry.get("kind"), str):
                    continue
                if entry["kind"] not in {"term", "rule", "verification"}:
                    continue
                if entry.get("status") != "active":
                    continue
                if entry.get("meeting_id") is not None:
                    continue
                if not quality_view and entry.get("quality_only") and entry.get("origin") == "learned":
                    continue
                marker = retired_map.get(entry["id"])
                if marker and (
                    marker.get("relation") in {"revoke", "suspend", "forget"}
                    or (marker.get("effective_on") or "") <= today
                ):
                    continue
                if entry.get("superseded_on") and entry["superseded_on"] <= today:
                    continue
                groups = self._valid_groups(
                    db, project, entry, config,
                    quality_view=quality_view, memo=memo, artifact=artifact,
                )
                effective = self._with_supported_fields(entry, groups)
                if effective["effective_on"] > today:
                    continue
                if not self._may_use(effective, groups, None, tombstones):
                    continue
                aspect_slot = self._normalize_aspect_slot(effective["key"])
                scope_slot = self._normalize_scope_slot(effective["scope"])
                issue_slot = self._canonical_issue_slot(
                    subject=effective["subject"], aspect_key=aspect_slot,
                )
                antecedents.append({
                    "id": effective["id"],
                    "version": effective["version"],
                    "generation": "v10",
                    "origin": effective["origin"],
                    "curated": effective["origin"] in {"manual", "corrected"},
                    "quality_only": bool(effective.get("quality_only")),
                    "pinned": bool(effective.get("pinned")),
                    "kind": effective["kind"],
                    "subject": effective["subject"],
                    "key": effective["key"],
                    "aspect_key": aspect_slot,
                    "scope": effective["scope"],
                    "scope_slot": scope_slot,
                    "issue_slot": issue_slot,
                    "text": effective["text"],
                    "aliases": list(effective.get("aliases") or ()),
                    "effective_on": effective["effective_on"],
                    "superseded_on": effective.get("superseded_on"),
                    "superseded_by": effective.get("superseded_by"),
                    "asserted_at": float(effective.get("asserted_at") or effective.get("updated_at") or 0),
                    "updated_at": float(effective.get("updated_at") or 0),
                    "source_meeting_ids": sorted({g["meeting_id"] for g, _ in groups}),
                })
            except (KeyError, TypeError, ValueError):
                # Isolate corrupted or unrecognized legacy rows without guessing confirmed status (M36).
                continue
        return antecedents

    def migrate_v31_batch(self, principal_or_project, *, batch_size=50, max_batches=None,
                          interrupt_after_batches=None):
        """Idempotent, cursor-resumable local v10 -> wb_memory_lookup mapping (§11.2 / M35–M37).

        Zero model/network calls; zero mutations to wb_business_memory_entry or quality_only.
        """
        require(batch_size >= 1, "batch_size must be positive", 400)
        with self.store.transaction() as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            self._reconcile_project_restrictions_in(db, project)
            mig_key = f"{project}:migration:v31"
            state = self._read(db, _CONTROL, mig_key) or {
                "kind": "migration",
                "schema_version": V11_SCHEMA_VERSION,
                "cursor": "",
                "status": "in_progress",
                "mapped_count": 0,
                "isolated_invalid_count": 0,
                "runs": 0,
            }
            if state.get("status") == "completed":
                # Second / subsequent calls verify any newly modified or excluded v10 cards idempotently.
                cursor = ""
            else:
                cursor = state.get("cursor") or ""

        batches_done = 0
        while True:
            if max_batches is not None and batches_done >= max_batches:
                break
            if interrupt_after_batches is not None and batches_done >= interrupt_after_batches:
                raise sqlite3.OperationalError("simulated batch interruption")
            with self.store.transaction() as db:
                self._reconcile_project_restrictions_in(db, project)
                config = self._config(db, project)
                quality_view = self._quality_trial()
                tombstones = self._project_rows(db, _FORGOTTEN, project)
                retired_map = self._retired_controls(db, project)
                memo = self._new_memo()
                prefix, upper = project + ":", project + ";"
                start_id = (project + ":" + cursor) if cursor else prefix
                rows = db.execute(
                    """SELECT id, data FROM records
                       WHERE kind=? AND id>? AND id<?
                       ORDER BY id ASC LIMIT ?""",
                    (_ENTRY, start_id, upper, batch_size),
                ).fetchall()
                if not rows:
                    final_count = db.execute(
                        "SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                        (_LOOKUP, f"{project}:v10:", f"{project}:v10;"),
                    ).fetchone()[0]
                    mig_state = self._read(db, _CONTROL, mig_key) or state
                    mig_state.update(
                        cursor="",
                        status="completed",
                        mapped_count=int(final_count),
                        runs=int(mig_state.get("runs") or 0) + 1,
                        updated_at=time.time(),
                    )
                    self.store._put(db, _CONTROL, mig_key, mig_state)
                    return mig_state

                isolated_invalid = 0
                for row_id, raw in rows:
                    entry_id = row_id[len(prefix):]
                    lookup_id = f"{project}:v10:{entry_id}"
                    try:
                        entry = json.loads(raw)
                        if (not isinstance(entry, dict)
                                or entry.get("id") != entry_id
                                or entry.get("kind") not in {"term", "rule", "verification"}
                                or not isinstance(entry.get("version"), int)):
                            isolated_invalid += 1
                            self._delete(db, _LOOKUP, lookup_id)
                            continue
                    except (ValueError, TypeError):
                        isolated_invalid += 1
                        self._delete(db, _LOOKUP, lookup_id)
                        continue

                    marker = retired_map.get(entry_id)
                    retired_now = bool(
                        marker and (
                            marker.get("relation") in {"revoke", "suspend", "forget"}
                            or (marker.get("effective_on") or "") <= _today()
                        )
                    )
                    if (retired_now
                            or entry.get("status") != "active"
                            or (entry.get("superseded_on") and entry["superseded_on"] <= _today())
                            or (not quality_view and entry.get("quality_only") and entry.get("origin") == "learned")):
                        self._delete(db, _LOOKUP, lookup_id)
                        continue

                    groups = self._valid_groups(
                        db, project, entry, config,
                        quality_view=quality_view, memo=memo, artifact=True,
                    )
                    effective = self._with_supported_fields(entry, groups)
                    if not self._may_use(effective, groups, effective.get("meeting_id"), tombstones):
                        self._delete(db, _LOOKUP, lookup_id)
                        continue

                    aspect_slot = self._normalize_aspect_slot(effective["key"])
                    issue_slot = self._canonical_issue_slot(
                        subject=effective["subject"], aspect_key=aspect_slot,
                    )
                    existing_lookup = self._read(db, _LOOKUP, lookup_id)
                    idem_token = f"{entry_id}:{effective['version']}:{V11_SCHEMA_VERSION}"
                    if existing_lookup and existing_lookup.get("idempotency_key") == idem_token:
                        continue
                    self.store._put(db, _LOOKUP, lookup_id, {
                        "id": f"v10:{entry_id}",
                        "project_id": project,
                        "issue_id": issue_slot,
                        "antecedent_entry_id": entry_id,
                        "source_version": effective["version"],
                        "schema_version": V11_SCHEMA_VERSION,
                        "idempotency_key": idem_token,
                        "term_kind": "v10_antecedent",
                        "surface": effective["subject"],
                        "norm_key": _canonical(effective["subject"]),
                        "aspect_key": aspect_slot,
                        "scope": effective["scope"],
                        "origin": effective["origin"],
                        "quality_only": bool(effective.get("quality_only")),
                        "meeting_id": groups[0][0]["meeting_id"] if len(groups) == 1 else None,
                        "updated_at": time.time(),
                    })

                cursor = rows[-1][0][len(prefix):]
                mig_state = self._read(db, _CONTROL, mig_key) or state
                mig_state.update(
                    cursor=cursor,
                    status="in_progress" if len(rows) == batch_size else "in_progress",
                    isolated_invalid_count=int(mig_state.get("isolated_invalid_count") or 0) + isolated_invalid,
                    updated_at=time.time(),
                )
                self.store._put(db, _CONTROL, mig_key, mig_state)
                batches_done += 1

        with self.store.read_transaction() as db:
            return self._read(db, _CONTROL, f"{project}:migration:v31")

    # ------------------------------------------------------------------
    # Cross-Generation Retirement & v11 Fact Ingestion (F2 / F3 / F5)
    # ------------------------------------------------------------------

    def retire_v10_antecedent_in(
        self,
        db,
        project,
        entry_id,
        *,
        relation,
        by_fact_id,
        effective_from=None,
        issue_id="",
        aspect_key="",
        actor_origin="learned",
        partial_or_conditional=False,
    ):
        """Retire or supersede an old v10 card in the same transaction using native build-93 contracts."""
        require(relation in {"replace", "revoke", "suspend", "forget"}, "不支持的跨代退役动作", 400)
        entry = self._read(db, _ENTRY, _entry_key(project, entry_id))
        if not entry or entry.get("status") == "forgotten":
            return "not_found"
        if entry.get("origin") in {"manual", "corrected"} and actor_origin == "learned":
            # Automatic v11 extraction must never silently override user-curated v10 cards (§07.4 / M38).
            return "protected_manual_v10"
        today = _today()
        eff_date = self._date_prefix(effective_from, today)
        scope_digest = _token(_claim_text(entry.get("scope", "")))

        if relation == "forget":
            with self._view_cache_lock:
                self._view_cache.clear()
            db.execute("PRAGMA secure_delete=ON")
            self.store._put(db, _FORGOTTEN, _entry_key(project, entry_id), {
                **self._fingerprint(entry),
                "entry_id": entry_id,
                "allowed_meeting": None,
                "created_at": time.time(),
            })
            self._revise(
                db, project, entry,
                text="", aliases=[], groups=[], subject="", key="", scope="",
                pinned=False, status="forgotten",
            )
        else:
            evo = self._load_evolution_module()
            if evo is not None and hasattr(evo, "compute_v10_retirement_patch"):
                patch = evo.compute_v10_retirement_patch(
                    entry,
                    relation=relation,
                    effective_date=eff_date,
                    successor_id=by_fact_id,
                    partial_or_conditional=partial_or_conditional,
                )
            elif relation == "replace" and not partial_or_conditional:
                patch = {"status": "active", "superseded_on": eff_date, "superseded_by": by_fact_id}
            else:
                patch = {"status": "disabled", "superseded_on": eff_date, "superseded_by": by_fact_id}
            self._revise(db, project, entry, **patch)
            if patch.get("status") == "disabled" or eff_date <= today:
                db.execute(
                    "DELETE FROM wb_business_memory_terms WHERE project=? AND entry_id=?",
                    (project, entry_id),
                )
                self.store._put(db, _FORGOTTEN, f"{project}:v31-retired:{entry_id}", {
                    **self._fingerprint(entry),
                    "entry_id": entry_id,
                    "effective_on": max(eff_date, entry.get("effective_on") or eff_date),
                    "allowed_meeting": None,
                    "retirement_only": True,
                    "created_at": time.time(),
                })

        self.store._put(db, _CONTROL, f"{project}:retired:{entry_id}", {
            "kind": "retired",
            "target_id": entry_id,
            "target_gen": "v10",
            "issue_id": issue_id or self._canonical_issue_slot(subject=entry.get("subject"), aspect_key=aspect_key or entry.get("key")),
            "aspect_key": self._normalize_aspect_slot(aspect_key or entry.get("key")),
            "scope_digest": scope_digest,
            "relation": relation,
            "retired_by": by_fact_id,
            "effective_on": eff_date,
            "retired_at": time.time(),
        })
        self._delete(db, _LOOKUP, f"{project}:v10:{entry_id}")
        return "retired"

    @staticmethod
    def _fact_has_trusted_effective_window(fact):
        """V3.1 F5 / §03.4 / §06.2: time_trusted=False without independent absolute effective_from stays history-only."""
        if bool(fact.get("time_trusted")):
            return True
        if bool(fact.get("has_explicit_effective_window") or fact.get("effective_from_explicit")) and BusinessMemory._date_prefix(fact.get("effective_from")):
            return True
        return False

    @staticmethod
    def _render_v11_card_text(fact, extra_qualifiers=()):
        if fact.get("card_text"):
            base = str(fact["card_text"]).strip()
        else:
            subj = (fact.get("subject") or fact.get("initiative") or "").strip()
            val = str(fact.get("value") or "").strip()
            aspect = str(fact.get("aspect_label") or "").strip()
            if subj and subj not in val:
                prefix = f"{subj}{aspect}" if aspect and aspect not in subj and aspect not in val else subj
                base = f"{prefix}：{val}"
            else:
                base = val
        base = base.rstrip("。.!！ ")
        qual_texts = []
        for q in ( *(fact.get("qualifiers") or ()), *extra_qualifiers ):
            q_text = (q.get("text") if isinstance(q, dict) else str(q)).strip().rstrip("。.!！ ")
            if q_text and q_text not in base and q_text not in qual_texts:
                qual_texts.append(q_text)
        if qual_texts:
            return f"{base}（{'；'.join(qual_texts)}）。"
        return f"{base}。" if base else ""

    def ingest_v11_facts(self, principal_or_project, meeting_id, facts, *,
                         recipient_id=None, connection=None, known_at=None, origin="learned"):
        """Validate and persist v11 fixed-slot facts with item-level + relation-level isolation."""
        require(self._memory_evolution_enabled(), "跨会事项演进当前已通过应急开关停用", 409)
        with (nullcontext(connection) if connection is not None else self.store.transaction()) as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            meeting = self._meeting(db, project, meeting_id)
            require(meeting and meeting["state"] == "ended" and meeting.get("mode") != "demo",
                    "来源会议不存在或尚未结束", 409)
            config = self._config(db, project)
            rid = recipient_id or config.get("recipient_id") or ""
            key = _entry_key(project, meeting_id)
            source = self._read(db, _SOURCE, key)
            require(not (source and source.get("excluded")), "该会议已被排除出业务记忆", 409)
            if not self._source_allowed(source, config, meeting):
                require(bool(config.get("enabled") and rid and config.get("recipient_id") == rid),
                        "请先为当前接收方开启业务记忆授权", 409)
                source = self._authorize_source(db, key, meeting, config, automatic=False)
            return self._ingest_v11_facts_in(
                db, project, meeting, source, facts,
                recipient_id=rid, known_at=known_at, origin=origin,
            )

    def _ingest_v11_facts_in(self, db, project, meeting, source, facts, *,
                             recipient_id="", known_at=None, origin="learned"):
        mid = meeting["id"]
        config = self._config(db, project)
        segments_by_sid = {
            seg["segment_id"]: seg for seg in self._ordered_segments(db, mid)
        }
        segments_by_num = {
            idx: seg for idx, seg in enumerate(segments_by_sid.values(), 1)
        }
        existing_facts = self._project_rows(db, _FACT, project)
        existing_aspects = [
            f.get("aspect_key") for f in existing_facts if isinstance(f, dict) and f.get("aspect_key")
        ]
        v10_by_id = {
            e["id"]: e for e in self._project_rows(db, _ENTRY, project)
            if isinstance(e, dict) and e.get("id")
        }
        v11_by_id = {
            f["id"]: f for f in existing_facts
            if isinstance(f, dict) and f.get("id") and not f.get("superseded_fact_at")
        }
        tombstones = self._project_rows(db, _FORGOTTEN, project)
        now_ts = time.time()
        known_iso = known_at if isinstance(known_at, str) and known_at.strip() else self._iso_from_ts(now_ts)

        m_occurred_at = meeting.get("occurred_at")
        m_time_source = meeting.get("time_source") or (
            "import_clock" if meeting.get("input_kind") == "audio_file" else "session_clock"
        )
        m_time_precision = meeting.get("time_precision") or (
            "unknown" if m_occurred_at is None else "second"
        )
        if "time_trusted" in meeting:
            m_time_trusted = bool(meeting["time_trusted"])
        else:
            m_time_trusted = meeting.get("input_kind") != "audio_file" and m_occurred_at is not None
        source_root = (
            (meeting.get("audio_import") or {}).get("audio_digest")
            or meeting.get("source_root")
            or mid
        )

        accepted = []
        diagnostics = {"accepted": 0, "rejected": [], "stripped_relations": 0, "protected_manual_v10": 0}

        for idx, raw in enumerate(facts or ()):
            if not isinstance(raw, dict) or "fields" in raw:
                # V3.1 F3: free-key `fields` dictionary is strictly rejected.
                diagnostics["rejected"].append({"index": idx, "reason": "free_fields_forbidden_or_invalid"})
                continue
            modality = raw.get("modality")
            kind = raw.get("kind") or "decision"
            subject = str(raw.get("subject") or "").strip()
            initiative = str(raw.get("initiative") or "").strip()
            raw_aspect = str(raw.get("aspect_key") or "").strip()
            value = str(raw.get("value") or "").strip()
            scope = str(raw.get("scope") or "").strip()
            if (modality not in {"proposed", "confirmed", "qualified", "progress"}
                    or kind not in {"term", "rule", "verification", "decision", "action_item"}
                    or len(subject) < 2 or not raw_aspect or not value):
                diagnostics["rejected"].append({"index": idx, "reason": "invalid_slot_fields"})
                continue
            if contains_credential_instruction(
                subject, initiative, raw_aspect, value, scope, str(raw.get("reason") or ""),
            ):
                diagnostics["rejected"].append({"index": idx, "reason": "credential_instruction"})
                continue

            # Bind evidence directly against this meeting's finalized segments (never historical directory values!).
            bound_evidence, ev_by_ref, ev_quotes = self._bind_v11_evidence(
                mid, raw, segments_by_sid, segments_by_num,
            )
            if not bound_evidence:
                diagnostics["rejected"].append({"index": idx, "reason": "missing_or_ungrounded_evidence"})
                continue
            joined_quotes = " ".join(ev_quotes)
            if contains_credential_instruction(joined_quotes):
                diagnostics["rejected"].append({"index": idx, "reason": "credential_instruction"})
                continue
            # Anti-hallucination / anti-catalog-echo check (M42): numeric/key value of an affirmative
            # decision must be supported by the cited meeting utterances, not copied from historical catalog!
            num_val = raw.get("numeric_value")
            if num_val is not None and not isinstance(num_val, bool) and isinstance(num_val, (int, float)):
                fig_str = str(int(num_val)) if float(num_val).is_integer() else str(num_val)
                if fig_str not in _extract_figures(joined_quotes) and fig_str not in folded(joined_quotes):
                    diagnostics["rejected"].append({"index": idx, "reason": "ungrounded_numeric_value"})
                    continue

            # Validate qualifiers (M42: damaged/unsupported qualifiers on an affirmative fact reject the whole entry!).
            raw_qualifiers = raw.get("qualifiers") or []
            if not isinstance(raw_qualifiers, list):
                diagnostics["rejected"].append({"index": idx, "reason": "invalid_qualifiers"})
                continue
            valid_qualifiers = []
            qualifier_damaged = False
            for q_item in raw_qualifiers:
                if not isinstance(q_item, dict):
                    qualifier_damaged = True
                    break
                q_text = str(q_item.get("text") or "").strip()
                q_role = str(q_item.get("role") or "requirement").strip()
                q_eids = q_item.get("evidence_ids") or []
                if len(q_text) < 2 or not isinstance(q_eids, list) or not q_eids:
                    qualifier_damaged = True
                    break
                mapped_q_refs = []
                q_quotes = []
                for q_ref in q_eids:
                    ref_key = str(q_ref)
                    if ref_key in ev_by_ref:
                        mapped_q_refs.append(ref_key)
                        q_quotes.append(ev_by_ref[ref_key]["_quote"])
                    elif isinstance(q_ref, int) and q_ref in segments_by_num:
                        seg = segments_by_num[q_ref]
                        r_label = f"q{len(bound_evidence) + 1}"
                        ev_doc = self._make_v11_evidence_ref(mid, r_label, seg, seg["text"])
                        bound_evidence.append({k: v for k, v in ev_doc.items() if k != "_quote"})
                        ev_by_ref[r_label] = ev_doc
                        mapped_q_refs.append(r_label)
                        q_quotes.append(seg["text"])
                if not mapped_q_refs or contains_credential_instruction(q_text):
                    qualifier_damaged = True
                    break
                # Verify qualifier wording is grounded in its cited utterance(s) rather than corrupted/invented.
                q_joined = " ".join(q_quotes)
                q_figs = set(re.findall(r"\d+(?:\.\d+)?", folded(q_text)))
                if q_figs and not q_figs.issubset(_extract_figures(q_joined)):
                    qualifier_damaged = True
                    break
                q_pairs = _pairs(_canonical(q_text))
                if q_pairs and not (q_pairs & _pairs(_canonical(q_joined))):
                    qualifier_damaged = True
                    break
                valid_qualifiers.append({
                    "role": q_role,
                    "text": q_text,
                    "evidence_ids": mapped_q_refs,
                })
            if qualifier_damaged:
                diagnostics["rejected"].append({"index": idx, "reason": "damaged_or_ungrounded_qualifier"})
                continue

            aspect_key = self._normalize_aspect_slot(raw_aspect, existing_keys=existing_aspects)
            if aspect_key not in existing_aspects:
                existing_aspects.append(aspect_key)
            scope_slot = self._normalize_scope_slot(scope)
            issue_id = str(raw.get("issue_id") or "").strip() or self._canonical_issue_slot(
                initiative=initiative, subject=subject, aspect_key=aspect_key,
            )

            fact_occurred_at = raw.get("occurred_at") if "occurred_at" in raw else m_occurred_at
            fact_time_source = raw.get("time_source") or m_time_source
            fact_time_precision = raw.get("time_precision") or m_time_precision
            if "time_trusted" in raw and raw["time_trusted"] is not None:
                fact_time_trusted = bool(raw["time_trusted"]) and fact_occurred_at is not None
            else:
                fact_time_trusted = bool(m_time_trusted) and fact_occurred_at is not None

            explicit_eff_from = raw.get("effective_from")
            if isinstance(explicit_eff_from, str) and explicit_eff_from.strip():
                # Relative words like "下周" without an ISO date cannot form an explicit effective_from (§03.4 / M44).
                parsed_eff = self._date_prefix(explicit_eff_from)
                if not parsed_eff:
                    explicit_eff_from = None
            else:
                explicit_eff_from = None
            eff_from_explicit = bool(explicit_eff_from is not None or raw.get("has_explicit_effective_window"))
            effective_from = explicit_eff_from or (fact_occurred_at if fact_time_trusted else None)

            # Relation-level isolation (§10.1 F3 / M28 / M42): strip invalid or cyclic target relations while retaining valid fact.
            fact_id = str(raw.get("id") or "").strip() or f"fact-{uuid4().hex[:12]}"
            existing_adj = {}
            for ef_id, ef_doc in v11_by_id.items():
                targets = {
                    c.get("target") for c in (ef_doc.get("changes") or ())
                    if isinstance(c, dict) and c.get("target") and c.get("relation") in {"replace", "revoke", "suspend"}
                }
                if targets:
                    existing_adj[ef_id] = targets

            raw_changes = raw.get("changes") or []
            valid_changes = []
            for ch in raw_changes if isinstance(raw_changes, list) else ():
                if not isinstance(ch, dict):
                    diagnostics["stripped_relations"] += 1
                    continue
                rel = ch.get("relation")
                if rel not in {"add", "supplement", "replace", "suspend", "revoke", "resume"}:
                    diagnostics["stripped_relations"] += 1
                    continue
                target = str(ch.get("target") or "").strip()
                ch_aspect = self._normalize_aspect_slot(ch.get("aspect_key") or aspect_key, existing_keys=existing_aspects)
                if rel == "add" and not target:
                    valid_changes.append({"relation": "add", "target": "", "aspect_key": ch_aspect})
                    continue
                if not target or target.startswith("__invalid_local_ref__:") or target == fact_id:
                    diagnostics["stripped_relations"] += 1
                    continue
                if rel in {"replace", "revoke", "suspend"} and self._graph_reaches(existing_adj, target, fact_id):
                    diagnostics["stripped_relations"] += 1
                    continue
                target_v10 = v10_by_id.get(target)
                target_v11 = v11_by_id.get(target)
                if not target_v10 and not target_v11:
                    diagnostics["stripped_relations"] += 1
                    continue
                if target_v10 and target_v10.get("status") == "forgotten":
                    diagnostics["stripped_relations"] += 1
                    continue
                if target_v11 and target_v11.get("status") == "forgotten":
                    diagnostics["stripped_relations"] += 1
                    continue
                valid_changes.append({
                    "relation": rel,
                    "target": target,
                    "target_gen": "v10" if target_v10 else "v11",
                    "aspect_key": ch_aspect,
                })

            fact_origin = origin if origin in {"learned", "manual", "corrected"} else "learned"
            card_probe = {
                "subject": subject,
                "initiative": initiative,
                "value": value,
                "qualifiers": valid_qualifiers,
                "card_text": raw.get("text"),
            }
            rendered_text = self._render_v11_card_text(card_probe)

            # Check _FORGOTTEN anti-relearning tombstones (skip retirement_only markers for newer replacements).
            active_forgets = [t for t in tombstones if not t.get("retirement_only")]
            probe_item = {
                "id": fact_id,
                "kind": kind if kind in {"term", "rule", "verification"} else "rule",
                "subject": subject,
                "aliases": [a for a in (raw.get("aliases") or ()) if isinstance(a, str)],
                "key": aspect_key,
                "scope": scope,
                "effective_on": self._date_prefix(effective_from, _today()),
                "text": rendered_text,
                **({"asserted_at": now_ts} if fact_origin in {"manual", "corrected"} else {}),
            }
            if self._prevent_relearning(
                active_forgets, probe_item,
                changed_scope=bool(scope),
                changed_date=bool(eff_from_explicit),
                meeting_id=mid,
            ):
                diagnostics["rejected"].append({"index": idx, "reason": "forgotten_memory"})
                continue

            chap_complete = bool(raw.get("chapter_complete", True) is not False)
            cond_complete = bool(
                chap_complete
                and raw.get("conditions_complete", True) is not False
                and "限定条件转写未完成" not in joined_quotes
            )
            fact_doc = {
                "id": fact_id,
                "version": int(raw.get("version") or 1),
                "project_id": project,
                "meeting_id": mid,
                "initiative_id": self._normalize_entity_root(initiative or subject),
                "initiative": initiative or subject,
                "subject": subject,
                "issue_id": issue_id,
                "schema_version": V11_SCHEMA_VERSION,
                "writer_pipeline": V11_REVIEW_PIPELINE,
                "kind": kind,
                "modality": modality,
                "scope": scope,
                "scope_slot": scope_slot,
                "aspect_key": aspect_key,
                "value": value,
                "numeric_value": num_val if isinstance(num_val, (int, float)) and not isinstance(num_val, bool) else None,
                "unit": self._normalize_v11_unit(raw.get("unit"), value),
                "aliases": [a for a in (raw.get("aliases") or ()) if isinstance(a, str) and _has(a, joined_quotes)][:6],
                "qualifiers": valid_qualifiers,
                "changes": valid_changes,
                "reason": str(raw.get("reason") or "").strip(),
                "text": rendered_text,
                "occurred_at": fact_occurred_at,
                "effective_from": effective_from,
                "effective_from_explicit": eff_from_explicit,
                "has_explicit_effective_window": eff_from_explicit,
                "effective_to": raw.get("effective_to"),
                "known_at": known_iso,
                "time_source": fact_time_source,
                "time_precision": fact_time_precision,
                "time_trusted": fact_time_trusted,
                "is_exception": bool(raw.get("is_exception")),
                "chapter_complete": chap_complete,
                "conditions_complete": cond_complete,
                "source_root": str(raw.get("source_root") or source_root),
                "evidence": bound_evidence,
                "evidence_ids": [ev["ref"] for ev in bound_evidence],
                "origin": fact_origin,
                "status": "active",
                "grant_id": source["grant_id"],
                "recipient_id": recipient_id or source.get("recipient_id", ""),
                "created_at": now_ts,
                "updated_at": now_ts,
            }
            self.store._put(db, _FACT, _entry_key(project, fact_id), fact_doc)
            v11_by_id[fact_id] = fact_doc
            self._sync_v11_fact_seg_ref_in(db, project, fact_doc)
            self._index_v11_fact_lookups_in(db, project, fact_doc)

            # Execute cross-generation & intra-v11 state transitions ONLY when confirmed AND time window is trusted (F5 & §3.3).
            if modality == "confirmed" and self._fact_has_trusted_effective_window(fact_doc):
                eff_date = self._date_prefix(effective_from, _today())
                for ch in valid_changes:
                    rel = ch["relation"]
                    target_id = ch["target"]
                    if not target_id:
                        continue
                    if rel == "resume":
                        for cid in self._deref_v11_lifecycle_chain(target_id, v11_by_id):
                            marker = self._read(db, _CONTROL, f"{project}:retired:{cid}")
                            if marker and marker.get("relation") == "suspend":
                                self._delete(db, _CONTROL, f"{project}:retired:{cid}")
                                self._delete(db, _FORGOTTEN, f"{project}:v31-retired:{cid}")
                                if cid in v10_by_id and v10_by_id[cid].get("status") == "disabled":
                                    self._revise(
                                        db, project, v10_by_id[cid],
                                        status="active", superseded_on=None, superseded_by=None,
                                    )
                        continue
                    if rel not in {"replace", "revoke", "suspend"}:
                        continue
                    if target_id in v10_by_id:
                        partial_cond = bool(
                            fact_doc.get("is_exception")
                            or (scope_slot and self._normalize_scope_slot(v10_by_id[target_id].get("scope", "")) != scope_slot)
                        )
                        outcome = self.retire_v10_antecedent_in(
                            db, project, target_id,
                            relation=rel,
                            by_fact_id=fact_id,
                            effective_from=eff_date,
                            issue_id=issue_id,
                            aspect_key=aspect_key,
                            actor_origin=fact_origin,
                            partial_or_conditional=partial_cond,
                        )
                        if outcome == "protected_manual_v10":
                            diagnostics["protected_manual_v10"] += 1
                    elif target_id in v11_by_id:
                        chain_ids = self._deref_v11_lifecycle_chain(target_id, v11_by_id)
                        # Also propagate across non-exception supplement predecessors (M07: f4 replace -> f2 supplement -> f1)
                        sup_queue = list(chain_ids)
                        seen_ret = set(chain_ids)
                        while sup_queue:
                            cur_tid = sup_queue.pop()
                            cur_doc = v11_by_id.get(cur_tid)
                            if not isinstance(cur_doc, dict) or cur_doc.get("is_exception"):
                                continue
                            for sub_ch in cur_doc.get("changes") or ():
                                stid = sub_ch.get("target")
                                if sub_ch.get("relation") == "supplement" and stid and stid not in seen_ret and stid in v11_by_id:
                                    seen_ret.add(stid)
                                    chain_ids.append(stid)
                                    sup_queue.append(stid)
                        for cid in chain_ids:
                            if cid in v11_by_id:
                                self._retire_v11_target_in(
                                    db, project, v11_by_id[cid],
                                    relation=rel, by_fact_id=fact_id, effective_on=eff_date,
                                    actor_origin=fact_origin, retired_known_at=known_iso,
                                )

            self._touch_v11_issue_in(db, project, fact_doc)
            accepted.append(fact_doc)
            diagnostics["accepted"] += 1

        if accepted:
            self._bump_memory(db, project)
        return {"accepted": accepted, "diagnostics": diagnostics}

    def _retire_v11_target_in(self, db, project, target_fact, *, relation, by_fact_id, effective_on, actor_origin, retired_known_at=None):
        if target_fact.get("origin") in {"manual", "corrected"} and actor_origin == "learned":
            return "protected_manual_v11"
        tid = target_fact["id"]
        self.store._put(db, _CONTROL, f"{project}:retired:{tid}", {
            "kind": "retired",
            "target_id": tid,
            "target_gen": "v11",
            "issue_id": target_fact.get("issue_id", ""),
            "aspect_key": target_fact.get("aspect_key", ""),
            "scope_digest": _token(_claim_text(self._normalize_scope_slot(target_fact.get("scope", "")))),
            "relation": relation,
            "retired_by": by_fact_id,
            "effective_on": effective_on,
            "retired_known_at": retired_known_at,
            "retired_at": time.time(),
        })
        self._bump_bm_epoch(db)
        self._clear_v31_lookup_cache()
        return "retired"

    @staticmethod
    def _make_v11_evidence_ref(mid, ref_label, segment, quote_text):
        offset = segment["text"].find(quote_text)
        if offset < 0:
            offset = 0
            quote_text = segment["text"]
        doc = {
            "ref": ref_label,
            "meeting_id": mid,
            "segment_id": segment["segment_id"],
            "revision": segment["revision"],
            "event_seq": segment["event_seq"],
            "offset": offset,
            "length": len(quote_text),
            "quote": quote_text,
            "quote_hash": _token(quote_text),
            "_quote": quote_text,
        }
        if segment.get("speaker") is not None:
            doc["speaker"] = segment["speaker"]
        return doc

    def _bind_v11_evidence(self, mid, raw, segments_by_sid, segments_by_num):
        bound = []
        by_ref = {}
        quotes = []
        if isinstance(raw.get("evidence"), list) and raw["evidence"]:
            for idx, ev in enumerate(raw["evidence"], 1):
                if not isinstance(ev, dict):
                    return [], {}, []
                sid = str(ev.get("segment_id") or "").strip()
                seg = segments_by_sid.get(sid)
                if not seg:
                    return [], {}, []
                if "revision" in ev and ev["revision"] != seg["revision"]:
                    return [], {}, []
                if "offset" in ev and "length" in ev:
                    off, ln = int(ev["offset"]), int(ev["length"])
                    q_text = seg["text"][off:off + ln]
                else:
                    q_text = str(ev.get("quote") or seg["text"])
                if not q_text or q_text not in seg["text"]:
                    return [], {}, []
                ref_label = str(ev.get("ref") or f"q{idx}")
                doc = self._make_v11_evidence_ref(mid, ref_label, seg, q_text)
                if ev.get("quote_hash") and ev["quote_hash"] not in {"synthetic-placeholder", doc["quote_hash"]}:
                    return [], {}, []
                by_ref[ref_label] = doc
                bound.append({k: v for k, v in doc.items() if k != "_quote"})
                quotes.append(q_text)
            return bound, by_ref, quotes

        for idx, ref_id in enumerate(raw.get("evidence_ids") or (), 1):
            seg = None
            if isinstance(ref_id, int):
                seg = segments_by_num.get(ref_id)
            elif isinstance(ref_id, str):
                seg = segments_by_sid.get(ref_id) or (
                    segments_by_num.get(int(ref_id)) if ref_id.isdigit() else None
                )
            if not seg:
                return [], {}, []
            ref_label = str(ref_id)
            doc = self._make_v11_evidence_ref(mid, ref_label, seg, seg["text"])
            by_ref[ref_label] = doc
            bound.append({k: v for k, v in doc.items() if k != "_quote"})
            quotes.append(seg["text"])
        return bound, by_ref, quotes

    def _index_v11_fact_lookups_in(self, db, project, fact):
        fid = fact["id"]
        mid = fact["meeting_id"]
        terms = [("subject", fact["subject"])]
        if fact.get("initiative") and fact["initiative"] != fact["subject"]:
            terms.append(("initiative", fact["initiative"]))
        for alias in fact.get("aliases") or ():
            terms.append(("alias", alias))
        terms.append(("aspect", fact["aspect_key"]))
        evo = self._load_evolution_module()
        for t_kind, surface in terms:
            norm = _canonical(surface)
            if not norm:
                continue
            lid = f"{project}:f:{fid}:{t_kind}:{_token(norm)[:12]}"
            self.store._put(db, _LOOKUP, lid, {
                "id": f"f:{fid}:{t_kind}",
                "project_id": project,
                "initiative_id": fact["initiative_id"],
                "issue_id": fact["issue_id"],
                "meeting_id": mid,
                "fact_id": fid,
                "source_version": fact["version"],
                "term_kind": t_kind,
                "surface": surface,
                "norm_key": norm,
                "updated_at": fact["updated_at"],
            })
            if t_kind in {"subject", "initiative"} and evo is not None and hasattr(evo, "toneless_pinyin_variants"):
                try:
                    for py_key in evo.toneless_pinyin_variants(surface):
                        if isinstance(py_key, str) and py_key:
                            py_lid = f"{project}:f:{fid}:pinyin:{_token(py_key)[:12]}"
                            self.store._put(db, _LOOKUP, py_lid, {
                                "id": f"f:{fid}:pinyin:{_token(py_key)[:8]}",
                                "project_id": project,
                                "initiative_id": fact["initiative_id"],
                                "issue_id": fact["issue_id"],
                                "meeting_id": mid,
                                "fact_id": fid,
                                "source_version": fact["version"],
                                "term_kind": "pinyin",
                                "surface": surface,
                                "norm_key": py_key,
                                "updated_at": fact["updated_at"],
                            })
                except Exception:
                    pass

    def _touch_v11_issue_in(self, db, project, fact):
        issue_id = fact["issue_id"]
        ikey = _entry_key(project, issue_id)
        issue = self._read(db, _ISSUE, ikey) or {
            "issue_id": issue_id,
            "project_id": project,
            "initiative_id": fact["initiative_id"],
            "initiative": fact.get("initiative") or fact["subject"],
            "subject": fact["subject"],
            "aspect_keys": [],
            "scopes": [],
            "revision": 0,
            "cached_views": {},
            "next_effective_at": None,
        }
        if fact["aspect_key"] not in issue["aspect_keys"]:
            issue["aspect_keys"].append(fact["aspect_key"])
        if fact.get("scope") is not None and fact.get("scope", "") not in issue["scopes"]:
            issue["scopes"].append(fact.get("scope", ""))
        # Never store a single global shared "current_value"; invalidate per-actor/purpose/epoch cached views.
        issue["cached_views"] = {}
        issue["revision"] = int(issue.get("revision") or 0) + 1
        issue["updated_at"] = time.time()
        self.store._put(db, _ISSUE, ikey, issue)
        if (
            fact.get("status") == "active"
            and fact.get("modality") == "confirmed"
            and self._fact_has_trusted_effective_window(fact)
        ):
            scope_slot = fact.get("scope_slot") or self._normalize_scope_slot(fact.get("scope", ""))
            self._delete(db, _CONTROL, f"{project}:src_invalid:{issue_id}:{fact['aspect_key']}:{scope_slot}")

    def _wipe_v11_fact_in(self, db, project, fact):
        fid = fact["id"]
        wiped = {
            "id": fid,
            "version": int(fact.get("version") or 1) + 1,
            "project_id": project,
            "meeting_id": fact.get("meeting_id"),
            "issue_id": fact.get("issue_id", ""),
            "aspect_key": fact.get("aspect_key", ""),
            "scope": "",
            "scope_slot": "",
            "subject": "",
            "initiative": "",
            "initiative_id": "",
            "value": "",
            "numeric_value": None,
            "unit": "",
            "aliases": [],
            "qualifiers": [],
            "changes": [],
            "reason": "",
            "text": "",
            "evidence": [],
            "evidence_ids": [],
            "status": "forgotten",
            "schema_version": V11_SCHEMA_VERSION,
            "writer_pipeline": V11_REVIEW_PIPELINE,
            "updated_at": time.time(),
        }
        self.store._put(db, _FACT, _entry_key(project, fid), wiped)
        self._sync_v11_fact_seg_ref_in(db, project, None, fact_id=fid)
        db.execute(
            "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
            (_LOOKUP, f"{project}:f:{fid}:", f"{project}:f:{fid};"),
        )

    def forget_v11_fact(self, principal_or_project, fact_id):
        """Forget a v11 fact, securely erasing text/quotes while retaining opaque anti-relearn & anti-resurrect tombstones."""
        with self.store.transaction() as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            fkey = _entry_key(project, fact_id)
            fact = self._read(db, _FACT, fkey)
            require(fact and fact.get("status") != "forgotten", "这条事项记录已不可用", 404)
            with self._view_cache_lock:
                self._view_cache.clear()
            db.execute("PRAGMA secure_delete=ON")
            probe_entry = {
                "kind": fact["kind"] if fact["kind"] in {"term", "rule", "verification"} else "rule",
                "subject": fact.get("subject", ""),
                "aliases": fact.get("aliases", []),
                "key": fact.get("aspect_key", ""),
                "scope": fact.get("scope", ""),
                "effective_on": self._date_prefix(fact.get("effective_from"), _today()),
                "text": fact.get("text") or fact.get("value", ""),
            }
            if probe_entry["subject"] and probe_entry["text"]:
                self.store._put(db, _FORGOTTEN, f"{project}:v11:{fact_id}", {
                    **self._fingerprint(probe_entry),
                    "entry_id": fact_id,
                    "allowed_meeting": None,
                    "created_at": time.time(),
                })
            self.store._put(db, _CONTROL, f"{project}:retired:{fact_id}", {
                "kind": "retired",
                "target_id": fact_id,
                "target_gen": "v11",
                "issue_id": fact.get("issue_id", ""),
                "aspect_key": fact.get("aspect_key", ""),
                "scope_digest": _token(_claim_text(fact.get("scope", ""))),
                "relation": "forget",
                "retired_by": "owner_forget",
                "effective_on": _today(),
                "retired_at": time.time(),
            })
            self._wipe_v11_fact_in(db, project, fact)
            self._invalidate_project_issue_caches(db, project)
            self._bump_memory(db, project)

    def _purge_v31_meeting(self, db, project, meeting_id, *, delete_job=True):
        prefix, upper = project + ":", project + ";"
        fact_rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_FACT, prefix, upper),
        ).fetchall()
        touched = False
        invalidated_fact_ids = []
        for row_id, raw in fact_rows:
            fact = json.loads(raw)
            ev_mids = {
                ev.get("meeting_id") for ev in (fact.get("evidence") or ()) if isinstance(ev, dict)
            }
            if fact.get("meeting_id") == meeting_id or meeting_id in ev_mids:
                if not touched:
                    with self._view_cache_lock:
                        self._view_cache.clear()
                    db.execute("PRAGMA secure_delete=ON")
                    touched = True
                fid = fact.get("id")
                if fid and fact.get("status") == "active" and not fact.get("superseded_fact_at"):
                    invalidated_fact_ids.append(fid)
                    self._mark_slot_source_invalidated_in(db, project, fact, reason="source_deleted_or_excluded")
                self._delete(db, _FACT, row_id)
                if fid:
                    self._sync_v11_fact_seg_ref_in(db, project, None, fact_id=fid)
                    db.execute(
                        "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
                        (_LOOKUP, f"{project}:f:{fid}:", f"{project}:f:{fid};"),
                    )
        db.execute(
            "DELETE FROM records WHERE kind=? AND id>=? AND id<? AND json_extract(data,'$.meeting_id')=?",
            (_LOOKUP, prefix, upper, meeting_id),
        )
        if delete_job:
            self._delete(db, _FACT_JOB, _entry_key(project, meeting_id))
        self._retract_project_reminders_in(
            db, project,
            reason="source_deleted_or_excluded",
            source_meeting_id=meeting_id,
            fact_ids=frozenset(invalidated_fact_ids),
        )
        self._invalidate_project_issue_caches(db, project)

    @staticmethod
    def _sync_v11_fact_seg_ref_in(db, project, fact, *, fact_id=None):
        fid = (fact or {}).get("id") or fact_id
        if not fid:
            return
        ref_eid = f"v11:{fid}"
        db.execute("DELETE FROM wb_business_memory_seg_ref WHERE project=? AND entry_id=?", (project, ref_eid))
        if fact and fact.get("status") == "active" and not fact.get("superseded_fact_at"):
            refs = set()
            if fact.get("meeting_id"):
                refs.add((fact["meeting_id"], _MEETING_REF_SENTINEL))
            for ev in fact.get("evidence") or ():
                if ev.get("meeting_id") and ev.get("segment_id"):
                    refs.add((ev["meeting_id"], ev["segment_id"]))
            if refs:
                db.executemany(
                    "INSERT OR IGNORE INTO wb_business_memory_seg_ref VALUES (?,?,?,?)",
                    [(project, mid, sid, ref_eid) for mid, sid in refs],
                )

    def _sync_v31_seg_refs_on_init(self, db):
        if db.execute("SELECT 1 FROM records WHERE kind=? LIMIT 1", (_FACT,)).fetchone() is None:
            return
        if db.execute("SELECT 1 FROM wb_business_memory_seg_ref WHERE entry_id LIKE 'v11:%' LIMIT 1").fetchone() is not None:
            return
        for row_id, raw in db.execute("SELECT id, data FROM records WHERE kind=?", (_FACT,)):
            if ":" not in row_id:
                continue
            project = row_id.split(":", 1)[0]
            try:
                fact = json.loads(raw)
            except ValueError:
                continue
            self._sync_v11_fact_seg_ref_in(db, project, fact)

    def _invalidate_v31_segments(self, db, meeting, revisions, *, fact_ids=None):
        project, mid = meeting["project_id"], meeting["id"]
        prefix, upper = project + ":", project + ";"
        evo = self._load_evolution_module()
        affected_sids = set(revisions.keys()) if isinstance(revisions, dict) else None
        changed = False
        if fact_ids is not None:
            wanted = [_entry_key(project, fid) for fid in dict.fromkeys(fact_ids)]
            placeholders = ",".join("?" for _ in wanted)
            rows = db.execute(
                f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                (_FACT, *wanted),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<? AND json_extract(data,'$.meeting_id')=?",
                (_FACT, prefix, upper, mid),
            ).fetchall()
        for row_id, raw in rows:
            fact = json.loads(raw)
            if fact.get("status") != "active" or fact.get("superseded_fact_at"):
                continue
            ev_list = fact.get("evidence") or []
            if affected_sids is not None and not any(ev.get("segment_id") in affected_sids for ev in ev_list):
                continue
            rebound_list = []
            surviving_evs = []
            failed = False
            for ev in ev_list:
                seg = self._segment(db, mid, ev["segment_id"])
                if not seg:
                    failed = True
                    continue
                if seg["revision"] == ev["revision"]:
                    off, ln = ev.get("offset", 0), ev.get("length", len(seg["text"]))
                    if _token(seg["text"][off:off + ln]) == ev["quote_hash"]:
                        rebound_list.append(ev)
                        surviving_evs.append(ev)
                        continue
                # Attempt strict semantic-preserving rebind (§10.2 / M20).
                rebound_ev = self._try_rebind_single_evidence(evo, ev, seg, subject=fact.get("subject", ""))
                if rebound_ev is None:
                    failed = True
                    continue
                rebound_list.append(rebound_ev)
                surviving_evs.append(rebound_ev)
            if failed:
                db.execute("PRAGMA secure_delete=ON")
                fact["status"] = "disabled"
                fact["invalidated_reason"] = "evidence_changed"
                fact["conditions_complete"] = False
                if surviving_evs and fact.get("qualifiers"):
                    fact["surviving_evidence"] = surviving_evs
                fact["version"] = int(fact.get("version") or 1) + 1
                fact["updated_at"] = time.time()
                self.store._put(db, _FACT, row_id, fact)
                self._mark_slot_source_invalidated_in(db, project, fact, reason="evidence_changed")
                self._sync_v11_fact_seg_ref_in(db, project, None, fact_id=fact["id"])
                db.execute(
                    "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
                    (_LOOKUP, f"{project}:f:{fact['id']}:", f"{project}:f:{fact['id']};"),
                )
                self._retract_project_reminders_in(
                    db, project,
                    reason="evidence_changed",
                    fact_ids=frozenset([fact["id"]]),
                )
                changed = True
            elif rebound_list != ev_list:
                fact["evidence"] = rebound_list
                fact["version"] = int(fact.get("version") or 1) + 1
                fact["updated_at"] = time.time()
                self.store._put(db, _FACT, row_id, fact)
                self._sync_v11_fact_seg_ref_in(db, project, fact)
                changed = True
        if changed:
            self._invalidate_project_issue_caches(db, project)
            self._bump_memory(db, project)

    @staticmethod
    def _try_rebind_single_evidence(evo, ev, new_segment, *, subject=""):
        if evo is not None and hasattr(evo, "rebind_evidence") and ev.get("quote"):
            try:
                res = evo.rebind_evidence(
                    original_segment_text=ev["quote"],
                    original_quote=ev["quote"],
                    original_offset=0,
                    original_speaker=ev.get("speaker"),
                    new_segment_text=new_segment.get("text") or "",
                    new_speaker=new_segment.get("speaker"),
                    new_revision=new_segment["revision"],
                    claim_subject=subject,
                )
                if getattr(res, "rebound", False):
                    updated = {
                        **ev,
                        "revision": res.new_revision,
                        "event_seq": new_segment["event_seq"],
                        "offset": res.new_offset,
                        "length": res.new_length,
                        "quote": res.new_quote,
                        "quote_hash": res.new_digest or _token(res.new_quote),
                    }
                    if new_segment.get("speaker") is not None:
                        updated["speaker"] = new_segment["speaker"]
                    return updated
                return None
            except Exception:
                return None
        # Conservative local fallback: exact quote hash must appear uniquely in new_segment without negation change.
        new_text = new_segment.get("text") or ""
        ln = int(ev.get("length") or 0)
        wanted_hash = ev.get("quote_hash")
        if ln <= 0 or not wanted_hash or len(new_text) < ln:
            return None
        matches = [
            pos for pos in range(0, len(new_text) - ln + 1)
            if _token(new_text[pos:pos + ln]) == wanted_hash
        ]
        if len(matches) != 1:
            return None
        pos = matches[0]
        prefix_ctx = new_text[max(0, pos - 6):pos]
        if _NEGATED.search(prefix_ctx) or any(ch in prefix_ctx for ch in "不非未别莫勿"):
            return None
        return {
            **ev,
            "revision": new_segment["revision"],
            "event_seq": new_segment["event_seq"],
            "offset": pos,
        }

    # ------------------------------------------------------------------
    # Original Meeting Time Revision Hook (V3.1 §03.4 / F5 / M44 / M55)
    # ------------------------------------------------------------------

    def on_meeting_time_updated(self, db, meeting, *, updated_at=None):
        """Append new fact versions on meeting date confirmation without backdating historical known_at."""
        project, mid = meeting["project_id"], meeting["id"]
        prefix, upper = project + ":", project + ";"
        rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<? AND json_extract(data,'$.meeting_id')=?",
            (_FACT, prefix, upper, mid),
        ).fetchall()
        if not rows:
            return
        now_ts = time.time() if updated_at is None else float(updated_at)
        known_iso = self._iso_from_ts(now_ts)
        new_occ = meeting.get("occurred_at")
        new_src = meeting.get("time_source") or "unknown"
        new_prec = meeting.get("time_precision") or ("unknown" if new_occ is None else "day")
        new_trusted = bool(meeting.get("time_trusted")) and new_occ is not None

        v10_by_id = {
            e["id"]: e for e in self._project_rows(db, _ENTRY, project)
            if isinstance(e, dict) and e.get("id")
        }
        v11_by_id = {
            f["id"]: f for f in self._project_rows(db, _FACT, project)
            if isinstance(f, dict) and f.get("id") and not f.get("superseded_fact_at")
        }

        for row_id, raw in rows:
            old_fact = json.loads(raw)
            if old_fact.get("status") != "active" or old_fact.get("superseded_fact_at"):
                continue
            if (old_fact.get("occurred_at") == new_occ
                    and old_fact.get("time_source") == new_src
                    and bool(old_fact.get("time_trusted")) == new_trusted
                    and old_fact.get("time_precision") == new_prec):
                continue
            # Preserve old_fact untouched for historical replay at known_at < known_iso!
            old_fact["superseded_fact_at"] = known_iso
            self.store._put(db, _FACT, row_id, old_fact)

            base_id = old_fact["id"].split("@r", 1)[0]
            next_ver = int(old_fact.get("version") or 1) + 1
            new_id = f"{base_id}@r{next_ver}"
            eff_from = (
                old_fact["effective_from"]
                if old_fact.get("effective_from_explicit")
                else (new_occ if new_trusted else None)
            )
            new_fact = {
                **{k: v for k, v in old_fact.items() if k != "superseded_fact_at"},
                "id": new_id,
                "previous_fact_id": old_fact["id"],
                "version": next_ver,
                "occurred_at": new_occ,
                "time_source": new_src,
                "time_precision": new_prec,
                "time_trusted": new_trusted,
                "effective_from": eff_from,
                "known_at": known_iso,
                "updated_at": now_ts,
            }
            self.store._put(db, _FACT, _entry_key(project, new_id), new_fact)
            v11_by_id[new_id] = new_fact
            self._sync_v11_fact_seg_ref_in(db, project, None, fact_id=old_fact["id"])
            self._sync_v11_fact_seg_ref_in(db, project, new_fact)
            self._index_v11_fact_lookups_in(db, project, new_fact)

            if new_fact.get("modality") == "confirmed" and self._fact_has_trusted_effective_window(new_fact):
                eff_date = self._date_prefix(eff_from, _today())
                for ch in new_fact.get("changes") or ():
                    rel = ch.get("relation")
                    target_id = ch.get("target")
                    if rel not in {"replace", "revoke", "suspend"} or not target_id:
                        continue
                    if target_id in v10_by_id:
                        v10_eff = v10_by_id[target_id].get("effective_on") or ""
                        if rel != "replace" or not v10_eff or eff_date >= v10_eff:
                            self.retire_v10_antecedent_in(
                                db, project, target_id,
                                relation=rel,
                                by_fact_id=new_id,
                                effective_from=eff_date,
                                issue_id=new_fact["issue_id"],
                                aspect_key=new_fact["aspect_key"],
                                actor_origin=new_fact.get("origin", "learned"),
                            )
                    elif target_id in v11_by_id:
                        t_fact = v11_by_id[target_id]
                        t_eff = self._date_prefix(t_fact.get("effective_from") or t_fact.get("occurred_at"), "")
                        if rel != "replace" or not t_eff or eff_date >= t_eff:
                            self._retire_v11_target_in(
                                db, project, t_fact,
                                relation=rel,
                                by_fact_id=new_id,
                                effective_on=eff_date,
                                actor_origin=new_fact.get("origin", "learned"),
                            )
            self._touch_v11_issue_in(db, project, new_fact)
        self._bump_memory(db, project)

    # ------------------------------------------------------------------
    # v11 Fact Validation, Deterministic Settlement, and Unified Ask Top-3
    # ------------------------------------------------------------------

    @staticmethod
    def _batch_get_json_records_in(db, kind, ids):
        """Batch-fetch `records` rows by primary key `(kind, id)` in chunks of 400 to eliminate N+1 point queries."""
        if not ids:
            return {}
        unique_ids = list(dict.fromkeys(ids))
        out = {}
        chunk_size = 400
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start:start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            for row_id, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                (kind, *chunk),
            ):
                try:
                    out[row_id] = json.loads(raw)
                except ValueError:
                    continue
        return out

    def _valid_project_v11_facts(self, db, project, config, *, artifact=False, known_at=None, include_incomplete=None):
        if not self._memory_evolution_enabled() or self._is_restore_fenced(db, project):
            return []
        allow_incomplete = (
            bool(known_at is not None and not artifact)
            if include_incomplete is None
            else bool(include_incomplete and not artifact)
        )
        known_ts = self._ts_from_iso(known_at) if known_at is not None else None
        prefix, upper = project + ":", project + ";"
        memo = self._new_memo()
        tombstones = [t for t in self._project_rows(db, _FORGOTTEN, project) if not t.get("retirement_only")]

        candidates_raw = []
        wanted_mids = set()
        wanted_seg_keys = set()

        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_FACT, prefix, upper),
        ):
            try:
                fact = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(fact, dict):
                continue
            f_status = fact.get("status")
            is_partial_cond_disabled = (
                allow_incomplete
                and f_status == "disabled"
                and fact.get("invalidated_reason") == "evidence_changed"
                and bool(fact.get("qualifiers"))
            )
            if f_status != "active" and not is_partial_cond_disabled:
                continue
            if known_ts is not None:
                f_known = self._ts_from_iso(fact.get("known_at"))
                if f_known is None or f_known > known_ts:
                    continue
                sup_at = self._ts_from_iso(fact.get("superseded_fact_at"))
                if sup_at is not None and sup_at <= known_ts:
                    continue
            else:
                if fact.get("superseded_fact_at"):
                    continue

            if contains_credential_instruction(
                fact.get("subject", ""), fact.get("value", ""), fact.get("text", ""),
                fact.get("scope", ""), fact.get("reason", ""),
            ):
                continue

            mid = fact.get("meeting_id")
            if mid:
                wanted_mids.add(mid)
                for ev in fact.get("evidence") or ():
                    sid = ev.get("segment_id", "")
                    if sid:
                        wanted_seg_keys.add(f"{mid}:{sid}")
            candidates_raw.append((fact, is_partial_cond_disabled))

        if not candidates_raw:
            return []

        meetings_by_id = self._batch_get_json_records_in(db, "wb_meeting", wanted_mids)
        sources_by_key = (
            {}
            if artifact
            else self._batch_get_json_records_in(
                db, _SOURCE, [_entry_key(project, mid) for mid in wanted_mids],
            )
        )
        segments_by_key = self._batch_get_json_records_in(db, "wb_segment", wanted_seg_keys)

        valid = []
        for fact, is_partial_cond_disabled in candidates_raw:
            mid = fact.get("meeting_id")
            if mid:
                meeting = meetings_by_id.get(mid)
                if (
                    not meeting
                    or meeting.get("project_id") != project
                    or meeting.get("state") != "ended"
                    or meeting.get("mode") == "demo"
                    or self.wb._is_meeting_local_only_active(meeting)
                    or self.wb._has_unapproved_local_only_segments(meeting)
                ):
                    continue
                if artifact:
                    src = self._artifact_source(
                        db, project, meeting,
                        {"grant_id": fact.get("grant_id"), "archive_used": bool(fact.get("archive_used"))},
                        memo=memo,
                    )
                    if not src:
                        continue
                else:
                    src = sources_by_key.get(_entry_key(project, mid))
                    if not self._source_allowed(src, config, meeting) or src.get("grant_id") != fact.get("grant_id"):
                        continue
                ev_list = fact.get("evidence") or ()
                valid_evs = []
                ev_ok = True
                for ev in ev_list:
                    sid = ev.get("segment_id", "")
                    seg = segments_by_key.get(f"{mid}:{sid}")
                    if (
                        not seg
                        or seg.get("type", "transcript.final") != "transcript.final"
                        or seg.get("transcript_disputed")
                        or self.wb._is_local_only_restricted_segment(meeting, seg)
                    ):
                        ev_ok = False
                        continue
                    if seg.get("revision") != ev.get("revision"):
                        ev_ok = False
                        continue
                    off, ln = int(ev.get("offset", 0)), int(ev.get("length", len(seg["text"])))
                    if _token(seg["text"][off:off + ln]) != ev.get("quote_hash"):
                        ev_ok = False
                        continue
                    valid_evs.append(ev)
                if not ev_ok:
                    if is_partial_cond_disabled and valid_evs:
                        fact = {**fact, "conditions_complete": False, "evidence": valid_evs}
                    else:
                        continue

            probe = {
                "id": fact["id"],
                "kind": fact["kind"] if fact["kind"] in {"term", "rule", "verification"} else "rule",
                "subject": fact.get("subject", ""),
                "aliases": fact.get("aliases") or [],
                "key": fact.get("aspect_key", ""),
                "scope": fact.get("scope", ""),
                "effective_on": self._date_prefix(fact.get("effective_from"), _today()),
                "text": fact.get("text") or fact.get("value", ""),
                **({"asserted_at": fact.get("updated_at", 0)} if fact.get("origin") in {"manual", "corrected"} else {}),
            }
            if probe["subject"] and probe["text"] and self._prevent_relearning(
                tombstones, probe,
                changed_scope=bool(probe["scope"]),
                changed_date=bool(fact.get("effective_from_explicit")),
            ):
                continue
            valid.append(fact)
        return valid

    def resolve_issue_state(
        self,
        principal_or_db,
        issue_or_subject,
        aspect_key,
        scope="",
        *,
        project_id=None,
        effective_at=None,
        known_at=None,
        purpose="ask",
        recipient_id=None,
        artifact=False,
    ):
        """Resolve (issue, aspect, scope) deterministically across v10 antecedents + v11 facts (§06.2)."""
        if not isinstance(principal_or_db, sqlite3.Connection):
            with self.store.read_transaction() as db:
                proj = self._owner(db, principal_or_db)
                rid = recipient_id or self._config(db, proj).get("recipient_id", "")
                return self._resolve_issue_state_in(
                    db, proj, issue_or_subject, aspect_key, scope,
                    effective_at=effective_at, known_at=known_at,
                    purpose=purpose, recipient_id=rid, artifact=artifact,
                )
        require(bool(project_id), "project_id is required when passing db connection", 400)
        return self._resolve_issue_state_in(
            principal_or_db, project_id, issue_or_subject, aspect_key, scope,
            effective_at=effective_at, known_at=known_at,
            purpose=purpose, recipient_id=recipient_id or "", artifact=artifact,
        )

    def _resolve_issue_state_in(
        self,
        db,
        project,
        issue_or_subject,
        aspect_key,
        scope="",
        *,
        effective_at=None,
        known_at=None,
        purpose="ask",
        recipient_id="",
        artifact=False,
    ):
        config = self._config(db, project)
        if not self._memory_evolution_enabled():
            return {"status": "disabled_by_kill_switch", "active": None, "history_only": [], "proposals": [], "progress": []}
        if self._is_restore_fenced(db, project):
            return {"status": "restore_fenced", "active": None, "history_only": [], "proposals": [], "progress": []}
        eff_day = self._date_prefix(effective_at, _today())
        norm_aspect = self._normalize_aspect_slot(aspect_key)
        norm_scope = self._normalize_scope_slot(scope)
        query_key_fold = folded(str(issue_or_subject or "")).strip()
        slot_issue = self._canonical_issue_slot(
            issue_id=issue_or_subject, initiative=issue_or_subject,
            subject=issue_or_subject, aspect_key=norm_aspect,
        )

        all_ants = self.list_v10_antecedents(
            db, project, config=config, as_of=eff_day, artifact=artifact,
        )
        all_v11 = self._valid_project_v11_facts(
            db, project, config, artifact=artifact, known_at=known_at, include_incomplete=True,
        )
        retired_map = self._retired_controls(db, project)
        src_invalid_map = self._source_invalidated_map_in(db, project)

        exact_issue_match = any(
            folded(str(f.get("issue_id") or "")).strip() == query_key_fold
            for f in all_v11
            if query_key_fold
        )

        def _collect_for_scope(target_scope):
            ants = [
                a for a in all_ants
                if (a["issue_slot"] == slot_issue or folded(a["subject"]).strip() == query_key_fold)
                and a["aspect_key"] == norm_aspect
                and a["scope_slot"] == target_scope
            ]
            if exact_issue_match:
                facts = [
                    f for f in all_v11
                    if folded(str(f.get("issue_id") or "")).strip() == query_key_fold
                    and self._normalize_aspect_slot(f.get("aspect_key")) == norm_aspect
                    and self._normalize_scope_slot(f.get("scope", "")) == target_scope
                ]
            else:
                facts = [
                    f for f in all_v11
                    if (
                        folded(str(f.get("issue_id") or "")).strip() == query_key_fold
                        or self._canonical_issue_slot(
                            issue_id=f.get("issue_id"),
                            initiative=f.get("initiative"),
                            subject=f.get("subject"),
                            aspect_key=f.get("aspect_key"),
                        ) == slot_issue
                    )
                    and self._normalize_aspect_slot(f.get("aspect_key")) == norm_aspect
                    and self._normalize_scope_slot(f.get("scope", "")) == target_scope
                ]
            return ants, facts

        slot_key_issue = str(issue_or_subject) if exact_issue_match else slot_issue
        ants_s, facts_s = _collect_for_scope(norm_scope)
        primary = self._settle_slot_items(
            antecedents=ants_s,
            facts=facts_s,
            retired_map=retired_map,
            eff_day=eff_day,
            slot_key=(slot_key_issue, norm_aspect, norm_scope),
            known_at=known_at,
        )
        if primary["status"] in {"empty", "history_only"} and (
            (slot_key_issue, norm_aspect, norm_scope) in src_invalid_map
            or (slot_issue, norm_aspect, norm_scope) in src_invalid_map
        ):
            primary = {**primary, "status": "incomplete_evidence_suspended", "active": None}
            return primary

        # M27 general scope fallback: when a sub-scope has no active/revoked/suspended/conflict/incomplete rule
        # (e.g. a sub-group not granted an exemption, or after a time-bounded exemption expired), fall back to general scope `""`.
        if norm_scope != "" and primary["status"] in {"empty", "history_only"}:
            ants_g, facts_g = _collect_for_scope("")
            if ants_g or facts_g:
                fallback = self._settle_slot_items(
                    antecedents=ants_g,
                    facts=facts_g,
                    retired_map=retired_map,
                    eff_day=eff_day,
                    slot_key=(slot_key_issue, norm_aspect, ""),
                    known_at=known_at,
                )
                if fallback["status"] == "active" and fallback.get("active"):
                    return {
                        **fallback,
                        "slot_key": (slot_key_issue, norm_aspect, norm_scope),
                        "inherited_from_general": True,
                        "history_only": [*primary.get("history_only", ()), *fallback.get("history_only", ())],
                    }
        return primary

    @staticmethod
    def _graph_reaches(adj, start_node, goal_node):
        if start_node == goal_node:
            return True
        stack = [start_node]
        visited = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            for nxt in adj.get(cur, ()):
                if nxt == goal_node:
                    return True
                if nxt not in visited:
                    stack.append(nxt)
        return False

    def _settle_slot_items(self, *, antecedents, facts, retired_map, eff_day, slot_key, known_at=None):
        """Pure per-slot settlement enforcing F2 (manual v10 protection), F5 (time_trusted=False isolation), M21, M02/M55, M07, M25-M27."""
        history_only = []
        proposals = []
        progress = []
        future_scheduled = []
        trusted_facts = []
        incomplete_facts = []
        known_ts = self._ts_from_iso(known_at) if known_at is not None else None

        for f in facts:
            if (
                f.get("conditions_complete") is False
                or f.get("chapter_complete") is False
                or f.get("status") == "disabled"
            ):
                incomplete_facts.append(f)
                continue
            if not self._fact_has_trusted_effective_window(f):
                # F5 / M55 / M2: untrusted-date fact (confirmed, progress, or proposed) goes strictly to history_only first!
                history_only.append(f)
                continue
            mod = f.get("modality")
            if mod == "proposed":
                proposals.append(f)
                continue
            if mod == "progress":
                progress.append(f)
                continue
            f_eff = self._date_prefix(f.get("effective_from") or f.get("occurred_at"), eff_day)
            f_to = self._date_prefix(f.get("effective_to"), None)
            if f_eff > eff_day:
                future_scheduled.append(f)
                continue
            if f_to and f_to <= eff_day:
                history_only.append(f)
                continue
            trusted_facts.append(f)

        # Manual / corrected v10 cards take priority over automatic v11 records (§07.4 / M38).
        curated_v10 = [a for a in antecedents if a["curated"]]
        learned_v10 = [a for a in antecedents if not a["curated"]]

        trusted_by_id = {f["id"]: f for f in trusted_facts}
        all_slot_facts_by_id = {f["id"]: f for f in facts if isinstance(f, dict) and f.get("id")}

        # Build full directed relation graph first and reject all SCC / cyclic edges unbiasedly (M28).
        raw_adj = {}
        for f in trusted_facts:
            if f.get("modality") != "confirmed":
                continue
            for ch in f.get("changes") or ():
                rel = ch.get("relation")
                target = ch.get("target")
                if target and rel in {"replace", "revoke", "suspend"}:
                    raw_adj.setdefault(f["id"], set()).add(target)

        cyclic_edges = {
            (src_id, dst_id)
            for src_id, targets in raw_adj.items()
            for dst_id in targets
            if self._graph_reaches(raw_adj, dst_id, src_id)
        }

        # Collect explicit relation targets among currently active trusted facts (and persistent retired markers!).
        superseded_targets = {}
        revoked_targets = {}
        suspended_targets = {}
        resumed_targets = {}
        supplements_by_target = {}
        revoking_facts = []

        all_slot_ids = set(all_slot_facts_by_id.keys()) | {a["id"] for a in antecedents if a.get("id")}
        slot_scope_digest = _token(_claim_text(slot_key[2]))

        for tid, marker in retired_map.items():
            if tid not in all_slot_ids:
                m_aspect = self._normalize_aspect_slot(marker.get("aspect_key")) if marker.get("aspect_key") else ""
                if m_aspect != slot_key[1]:
                    continue
                m_issue = str(marker.get("issue_id") or "").strip()
                if m_issue and m_issue != slot_key[0] and self._canonical_issue_slot(
                    issue_id=m_issue, initiative=m_issue, subject=m_issue, aspect_key=slot_key[1],
                ) != slot_key[0]:
                    continue
                if marker.get("scope_digest") and marker.get("scope_digest") != slot_scope_digest:
                    continue
            by_id = marker.get("retired_by")
            if by_id and (by_id, tid) in cyclic_edges:
                continue
            m_eff = marker.get("effective_on") or ""
            if m_eff and m_eff > eff_day:
                continue
            m_known = self._ts_from_iso(marker.get("retired_known_at"))
            if known_ts is not None and m_known is not None and m_known > known_ts:
                continue
            # If `by_id` is present in `facts` (not purged/deleted), let chronological replay of `trusted_facts`
            # decide its point-in-time state so future/resumed modifiers don't shadow earlier point-in-time queries.
            if by_id in all_slot_facts_by_id:
                continue
            m_rel = marker.get("relation")
            if m_rel == "replace":
                superseded_targets[tid] = by_id
            elif m_rel == "revoke":
                revoked_targets[tid] = by_id
            elif m_rel == "suspend":
                suspended_targets[tid] = by_id

        ordered_trusted = sorted(
            trusted_facts,
            key=lambda x: (
                self._date_prefix(x.get("effective_from") or x.get("occurred_at"), ""),
                x.get("occurred_at") or "",
                x.get("known_at") or "",
                x["id"],
            ),
        )
        _STANDALONE_REVOKE_VALUES = frozenset({"已撤销", "已作废", "撤销", "作废", "全部撤销", "撤销作废"})
        seen_prior_confirmed_ids = []
        for f in ordered_trusted:
            f_mod = f.get("modality")
            f_origin = f.get("origin", "learned")
            f_changes = f.get("changes") or ()
            if (
                f_mod == "confirmed"
                and not f_changes
                and _claim_text(f.get("value", "")) in _STANDALONE_REVOKE_VALUES
            ):
                revoking_facts.append(f)
                for pid in seen_prior_confirmed_ids:
                    revoked_targets[pid] = f["id"]
                    suspended_targets.pop(pid, None)
                continue
            for ch in f_changes:
                rel = ch.get("relation")
                target = ch.get("target")
                if not target or (f["id"], target) in cyclic_edges:
                    continue
                if any(a["id"] == target for a in curated_v10) and f_origin == "learned":
                    continue
                if f_mod == "confirmed":
                    chain_ids = self._deref_v11_lifecycle_chain(target, trusted_by_id)
                    if rel == "replace":
                        for cid in chain_ids:
                            superseded_targets[cid] = f["id"]
                    elif rel == "revoke":
                        revoking_facts.append(f)
                        for cid in chain_ids:
                            revoked_targets[cid] = f["id"]
                            suspended_targets.pop(cid, None)
                    elif rel == "suspend":
                        for cid in chain_ids:
                            if cid not in revoked_targets:
                                suspended_targets[cid] = f["id"]
                    elif rel == "resume":
                        for cid in chain_ids:
                            if cid in suspended_targets and cid not in revoked_targets:
                                suspended_targets.pop(cid, None)
                                resumed_targets[cid] = f["id"]
                    elif rel == "supplement":
                        if not f.get("is_exception"):
                            supplements_by_target.setdefault(target, []).append(f)
                elif f_mod == "qualified" and rel in {"supplement", "add"}:
                    if not f.get("is_exception"):
                        supplements_by_target.setdefault(target, []).append(f)
            if f_mod == "confirmed":
                seen_prior_confirmed_ids.append(f["id"])

        # M07 transitive supplement retirement: if `f4 replace -> f2` and `f2 supplement -> f1` (non-exception),
        # `f1` is transitively superseded/revoked/suspended along with `f2`.
        for state_map in (superseded_targets, revoked_targets, suspended_targets):
            queue = list(state_map.keys())
            while queue:
                cur_id = queue.pop()
                by_val = state_map[cur_id]
                cur_doc = trusted_by_id.get(cur_id)
                if isinstance(cur_doc, dict) and not cur_doc.get("is_exception"):
                    for ch in cur_doc.get("changes") or ():
                        stid = ch.get("target")
                        if ch.get("relation") == "supplement" and stid and stid not in state_map:
                            state_map[stid] = by_val
                            queue.append(stid)
                for sup_doc in supplements_by_target.get(cur_id, ()):
                    sid = sup_doc["id"]
                    if not sup_doc.get("is_exception") and sid not in state_map:
                        state_map[sid] = by_val
                        queue.append(sid)

        if curated_v10:
            surviving_curated = [
                a for a in curated_v10
                if a["id"] not in superseded_targets
                and a["id"] not in revoked_targets
                and a["id"] not in suspended_targets
            ]
            if len(surviving_curated) == 1:
                chosen = surviving_curated[0]
                return {
                    "status": "active",
                    "slot_key": slot_key,
                    "active": {
                        "id": chosen["id"],
                        "version": chosen["version"],
                        "generation": "v10",
                        "curated": True,
                        "subject": chosen["subject"],
                        "key": chosen["key"],
                        "aliases": chosen["aliases"],
                        "text": chosen["text"],
                        "scope": chosen["scope"],
                        "effective_on": chosen["effective_on"],
                        "settlement_key": ":".join(slot_key) + f":{eff_day}",
                    },
                    "history_only": history_only,
                    "proposals": proposals,
                    "progress": progress,
                    "future": future_scheduled,
                }
            if len({_claim_text(a["text"]) for a in surviving_curated}) > 1:
                return {
                    "status": "conflict",
                    "slot_key": slot_key,
                    "active": None,
                    "history_only": history_only,
                    "proposals": proposals,
                    "progress": progress,
                    "future": future_scheduled,
                }

        # Filter active confirmed v11 candidates (plus active time-bounded exception facts, M27) & active learned v10 antecedents.
        def _is_standalone_value_candidate(f):
            if f.get("is_exception") and f.get("modality") in {"confirmed", "qualified"} and f.get("value"):
                return True
            if f.get("modality") != "confirmed":
                return False
            if not (f.get("changes") or ()) and _claim_text(f.get("value", "")) in _STANDALONE_REVOKE_VALUES:
                return False
            return not any(
                ch.get("relation") in {"revoke", "suspend", "resume", "supplement"} and ch.get("target")
                for ch in (f.get("changes") or ())
            )

        confirmed_v11 = [
            f for f in trusted_facts
            if _is_standalone_value_candidate(f)
            and f["id"] not in superseded_targets
            and f["id"] not in revoked_targets
        ]
        suspended_now = [f for f in confirmed_v11 if f["id"] in suspended_targets]
        confirmed_v11 = [f for f in confirmed_v11 if f["id"] not in suspended_targets]

        # M27: Within the same sub-scope & effective window, an active exception rule overrides a general base rule.
        if any(f.get("is_exception") for f in confirmed_v11) and any(not f.get("is_exception") for f in confirmed_v11):
            confirmed_v11 = [f for f in confirmed_v11 if f.get("is_exception")]

        # M02 / M55 out-of-order historical backfill: an earlier-dated decision `H` (`eff_H < eff_M`)
        # that was ingested/date-confirmed AFTER a later-dated confirmed decision `M` (`known_H > known_M`)
        # could not have been explicitly targeted by `M`'s `replace` edge at `M`'s extraction time,
        # so `H` is archived into `history_only` rather than freezing the slot as concurrent `conflict`.
        if len(confirmed_v11) > 1:
            all_confirmed_lineage = [
                f for f in trusted_facts
                if f.get("modality") == "confirmed" and f["id"] not in revoked_targets
            ]
            backfilled_old_ids = set()
            for h in confirmed_v11:
                h_eff = self._date_prefix(h.get("effective_from") or h.get("occurred_at"), "")
                h_known = self._ts_from_iso(h.get("known_at"))
                if not h_eff or h_known is None:
                    continue
                h_targets = {ch.get("target") for ch in (h.get("changes") or ()) if ch.get("target")}
                for m in all_confirmed_lineage:
                    if m["id"] == h["id"] or m["id"] in h_targets:
                        continue
                    m_eff = self._date_prefix(m.get("effective_from") or m.get("occurred_at"), "")
                    m_known = self._ts_from_iso(m.get("known_at"))
                    if m_eff and m_known is not None and h_eff < m_eff and h_known > m_known:
                        backfilled_old_ids.add(h["id"])
                        break
            if backfilled_old_ids and len(backfilled_old_ids) < len(confirmed_v11):
                for h in confirmed_v11:
                    if h["id"] in backfilled_old_ids:
                        history_only.append(h)
                confirmed_v11 = [f for f in confirmed_v11 if f["id"] not in backfilled_old_ids]

        active_learned_v10 = [
            a for a in learned_v10
            if a["id"] not in superseded_targets
            and a["id"] not in revoked_targets
            and a["id"] not in suspended_targets
        ]

        # Collect candidates across surviving learned_v10 + confirmed_v11.
        candidates = []
        for f in confirmed_v11:
            extra_quals = []
            for sup_f in supplements_by_target.get(f["id"], ()):
                extra_quals.extend(sup_f.get("qualifiers") or ())
                if not sup_f.get("qualifiers") and sup_f.get("value"):
                    extra_quals.append({"role": "condition", "text": sup_f["value"]})
            for q_f in trusted_facts:
                if q_f.get("modality") == "qualified" and not q_f.get("changes") and not q_f.get("is_exception"):
                    extra_quals.extend(q_f.get("qualifiers") or [{"role": "condition", "text": q_f["value"]}])
            rendered = self._render_v11_card_text(f, extra_qualifiers=extra_quals)
            candidates.append({
                "id": f["id"],
                "version": int(f.get("version") or 1),
                "generation": "v11",
                "curated": f.get("origin") in {"manual", "corrected"},
                "subject": f.get("subject") or f.get("initiative") or "",
                "key": f.get("aspect_key") or "",
                "aliases": list(f.get("aliases") or ()),
                "text": rendered,
                "claim_norm": _claim_text(f.get("value") or rendered),
                "scope": f.get("scope") or "",
                "effective_on": self._date_prefix(f.get("effective_from") or f.get("occurred_at"), eff_day),
                "settlement_key": ":".join(slot_key) + f":{eff_day}",
                "source_root": f.get("source_root") or f.get("meeting_id") or f["id"],
            })

        for a in active_learned_v10:
            # If an agreeing v11 fact already represents the exact same claim/value, unify into 1 candidate!
            a_norm = _claim_text(a["text"])
            if any(
                c["claim_norm"] in a_norm or a_norm == _claim_text(c["text"])
                for c in candidates
            ):
                continue
            candidates.append({
                "id": a["id"],
                "version": a["version"],
                "generation": "v10",
                "curated": False,
                "subject": a["subject"],
                "key": a["key"],
                "aliases": a["aliases"],
                "text": a["text"],
                "claim_norm": a_norm,
                "scope": a["scope"],
                "effective_on": a["effective_on"],
                "settlement_key": ":".join(slot_key) + f":{eff_day}",
                "source_root": ",".join(a["source_meeting_ids"]) or a["id"],
            })

        if not candidates:
            has_retired_in_slot = any(
                (
                    tid in all_slot_ids
                    or (
                        self._normalize_aspect_slot(m.get("aspect_key")) == slot_key[1]
                        and (
                            not m.get("issue_id")
                            or m.get("issue_id") == slot_key[0]
                            or self._canonical_issue_slot(
                                issue_id=m.get("issue_id"),
                                initiative=m.get("issue_id"),
                                subject=m.get("issue_id"),
                                aspect_key=slot_key[1],
                            ) == slot_key[0]
                        )
                        and m.get("scope_digest") == slot_scope_digest
                    )
                )
                for tid, m in retired_map.items()
            )
            has_untrusted_history = any(not self._fact_has_trusted_effective_window(f) for f in history_only)
            if incomplete_facts:
                status = "incomplete_evidence_suspended"
            elif any(
                any(ch.get("relation") == "revoke" for ch in (f.get("changes") or ()))
                for f in trusted_facts if f.get("modality") == "confirmed"
            ) or revoked_targets:
                status = "revoked"
            elif suspended_now or suspended_targets:
                status = "suspended"
            elif has_untrusted_history:
                # M44: untrusted historical backfill takes precedence over future scheduled items at earlier dates!
                status = "history_only"
            elif future_scheduled:
                status = "future"
            elif history_only or has_retired_in_slot:
                status = "history_only"
            elif proposals:
                status = "proposed_only"
            else:
                status = "empty"
            return {
                "status": status,
                "slot_key": slot_key,
                "active": None,
                "revoking_fact": revoking_facts[-1] if revoking_facts else None,
                "suspended_fact": suspended_now[-1] if suspended_now else None,
                "slot_facts": trusted_facts,
                "history_only": history_only,
                "proposals": proposals,
                "progress": progress,
                "future": future_scheduled,
            }

        distinct_claims = {c["claim_norm"] for c in candidates}
        if len(distinct_claims) > 1:
            return {
                "status": "conflict",
                "slot_key": slot_key,
                "active": None,
                "conflicts": candidates,
                "slot_facts": trusted_facts,
                "history_only": history_only,
                "proposals": proposals,
                "progress": progress,
                "future": future_scheduled,
            }

        winner = sorted(
            candidates,
            key=lambda c: (not c["curated"], c["generation"] != "v11", -c["version"], c["id"]),
        )[0]
        return {
            "status": "active",
            "slot_key": slot_key,
            "active": winner,
            "independent_source_count": len({c["source_root"] for c in candidates}),
            "history_only": history_only,
            "proposals": proposals,
            "progress": progress,
            "future": future_scheduled,
        }

    def _unified_artifact_selection(self, db, project, recipient_id, question, *, config, as_of=None):
        """Unified v10 + v11 settlement before selecting at most 3 finished cards (V3.1 §07.4 / F2 / M38 / M55)."""
        if self._is_restore_fenced(db, project):
            return None
        eff_day = self._date_prefix(as_of, _today())
        context = folded(question)
        query_terms = _recall_query_terms(context)
        if not query_terms:
            return None

        antecedents = self.list_v10_antecedents(db, project, config=config, as_of=eff_day, artifact=True)
        v11_facts = self._valid_project_v11_facts(db, project, config, artifact=True)
        retired_map = self._retired_controls(db, project)

        # Group v10 antecedents & v11 facts into unified (issue_slot, aspect_slot, scope_slot) buckets.
        # Preserve distinct explicit v11 `issue_id`s while aligning v10 antecedents via explicit target or unique (entity, aspect, scope).
        v10_slot_override = {}
        ant_by_id = {a["id"]: a for a in antecedents}
        v11_slots_by_eas = {}
        for f in v11_facts:
            n_asp = self._normalize_aspect_slot(f.get("aspect_key"))
            n_scp = self._normalize_scope_slot(f.get("scope", ""))
            f_slot = (self._slot_issue_key_for_v11_fact(f), n_asp, n_scp)
            e_root = self._normalize_entity_root(f.get("initiative") or f.get("subject"))
            if e_root != "unassigned":
                v11_slots_by_eas.setdefault((e_root, n_asp, n_scp), set()).add(f_slot)
            for ch in f.get("changes") or ():
                tid = ch.get("target")
                if tid and tid in ant_by_id:
                    v10_slot_override[tid] = f_slot

        buckets = {}
        root_surfaces = {}
        for a in antecedents:
            slot = v10_slot_override.get(a["id"])
            if slot is None:
                e_root = self._normalize_entity_root(a["subject"])
                matching_v11_slots = v11_slots_by_eas.get((e_root, a["aspect_key"], a["scope_slot"]))
                if matching_v11_slots and len(matching_v11_slots) == 1:
                    slot = next(iter(matching_v11_slots))
                else:
                    slot = (a["issue_slot"], a["aspect_key"], a["scope_slot"])
            buckets.setdefault(slot, {"antecedents": [], "facts": []})["antecedents"].append(a)
            e_root = self._normalize_entity_root(a["subject"])
            if e_root != "unassigned":
                root_surfaces.setdefault(e_root, set()).update([e_root, folded(a["subject"]).strip()])
        for f in v11_facts:
            slot = (
                self._slot_issue_key_for_v11_fact(f),
                self._normalize_aspect_slot(f.get("aspect_key")),
                self._normalize_scope_slot(f.get("scope", "")),
            )
            buckets.setdefault(slot, {"antecedents": [], "facts": []})["facts"].append(f)
            for label in (f.get("initiative"), f.get("subject")):
                if label:
                    e_root = self._normalize_entity_root(label)
                    if e_root != "unassigned":
                        root_surfaces.setdefault(e_root, set()).update([e_root, folded(str(label)).strip()])

        # V3.1 §05.1–05.2 / M06 hard exclusion: when the question explicitly names specific known
        # initiatives/clients (e.g. 青杉 or 蓝鲸), never leak another initiative's cards via generic term overlap.
        mentioned_roots = {
            e_root for e_root, surfaces in root_surfaces.items()
            if any(len(s) >= 2 and _has(s, context) for s in surfaces)
        }

        ranked = []
        for slot, items in buckets.items():
            slot_entities = {
                self._normalize_entity_root(f.get("initiative") or f.get("subject"))
                for f in items["facts"]
            } | {
                self._normalize_entity_root(a["subject"])
                for a in items["antecedents"]
            }
            slot_entities.discard("unassigned")
            if not slot_entities:
                raw_ent = slot[0].split(":", 1)[0]
                if raw_ent not in {"unassigned", "issue"}:
                    slot_entities.add(raw_ent)
            if mentioned_roots and slot_entities and not (slot_entities & mentioned_roots):
                continue
            resolved = self._settle_slot_items(
                antecedents=items["antecedents"],
                facts=items["facts"],
                retired_map=retired_map,
                eff_day=eff_day,
                slot_key=slot,
            )
            if resolved["status"] != "active" or not resolved["active"]:
                continue
            active = resolved["active"]
            text = active["text"]
            scope = active["scope"]
            # Never truncate qualifiers/exceptions; skip whole card if over budget (§07.4).
            if len(text) > 400 or len(scope) > 120:
                continue
            if scope and not _has(scope, context) and self._normalize_scope_slot(scope) not in {
                self._normalize_scope_slot(tok) for tok in ("生产环境", "生产", "线上", "测试环境", "测试") if _has(tok, context)
            }:
                continue
            probe_entry = {
                "kind": "rule",
                "subject": active["subject"],
                "key": active["key"],
                "aliases": active["aliases"],
                "scope": scope,
                "text": text,
            }
            live_topics = " ".join([probe_entry["subject"], probe_entry["key"], *probe_entry["aliases"]])
            if not query_terms.intersection(_recall_query_terms(folded(live_topics))):
                continue
            score, _ = _recall_match(probe_entry, context, query_terms)
            if not score:
                continue
            ranked.append((
                score,
                bool(active["curated"]),
                {
                    "id": active["id"],
                    "version": active["version"],
                    "text": text,
                    "scope": scope,
                    "effective_on": active["effective_on"],
                    "settlement_key": active["settlement_key"],
                    "curated": bool(active["curated"]),
                    "generation": active["generation"],
                },
            ))

        ranked.sort(key=lambda item: (-item[0], not item[1], item[2]["id"]))
        cards = [
            {k: card[k] for k in ("id", "version", "text", "scope", "effective_on")}
            for _, _, card in ranked[:3]
        ]
        return {"epoch": config["artifact_grant"], "cards": cards} if cards else None

    # ------------------------------------------------------------------
    # V3.1 Phase C: Realtime Screening, Reminders, Continuity, Issues,
    # Corrections, 5s Undo, Async Verified Cleanups, and Job Recovery
    # ------------------------------------------------------------------

    def _mark_slot_source_invalidated_in(self, db, project, fact, *, reason="source_deleted"):
        if not isinstance(fact, dict):
            return
        issue_id = fact.get("issue_id") or self._canonical_issue_slot(
            initiative=fact.get("initiative"), subject=fact.get("subject"), aspect_key=fact.get("aspect_key"),
        )
        aspect_key = self._normalize_aspect_slot(fact.get("aspect_key"))
        scope_slot = fact.get("scope_slot") or self._normalize_scope_slot(fact.get("scope", ""))
        # Only decisive confirmed facts (or active slot facts) trigger slot-level source invalidation notice.
        if fact.get("modality") != "confirmed":
            return
        self.store._put(db, _CONTROL, f"{project}:src_invalid:{issue_id}:{aspect_key}:{scope_slot}", {
            "kind": "source_invalidated",
            "project_id": project,
            "issue_id": issue_id,
            "aspect_key": aspect_key,
            "scope_slot": scope_slot,
            "invalidated_fact_id": fact.get("id", ""),
            "reason": reason,
            "invalidated_at": time.time(),
        })
        self._bump_bm_epoch(db)
        self._clear_v31_lookup_cache()

    def _source_invalidated_map_in(self, db, project):
        prefix = f"{project}:src_invalid:"
        upper = f"{project}:src_invalid;"
        out = {}
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ):
            doc = json.loads(raw)
            key = (doc.get("issue_id", ""), doc.get("aspect_key", ""), doc.get("scope_slot", ""))
            out[key] = doc
        return out

    def _load_negative_bindings_in(self, db, project, *, evo=None):
        if evo is None:
            evo = self._load_evolution_module()
        prefix = f"{project}:neg_bind:"
        upper = f"{project}:neg_bind;"
        out = []
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ):
            doc = json.loads(raw)
            if evo is not None and hasattr(evo, "NegativeBinding"):
                try:
                    out.append(evo.NegativeBinding(
                        binding_id=doc["binding_id"],
                        project_id=doc["project_id"],
                        feature_key=doc.get("feature_key", ""),
                        wrong_target_id=doc["wrong_target_id"],
                        scope=doc.get("scope", ""),
                        source_version=int(doc.get("source_version") or 1),
                        meeting_id=doc.get("meeting_id"),
                        segment_id=doc.get("segment_id"),
                        created_at=float(doc.get("created_at") or 0.0),
                    ))
                except Exception:
                    continue
        return out

    @staticmethod
    def _extract_lookup_codes_and_models(fact):
        codes = []
        models = []
        for q in fact.get("qualifiers") or ():
            if not isinstance(q, dict):
                continue
            q_role = str(q.get("role") or "").strip().lower()
            q_txt = str(q.get("text") or "").strip()
            if not q_txt:
                continue
            if q_role in {"contract", "business_code", "contract_code", "code"}:
                codes.append(q_txt)
            for m_code in re.findall(r"\b[A-Z]{2,8}-\d{3,8}\b", q_txt):
                if m_code not in codes:
                    codes.append(m_code)
        for field_val in (fact.get("scope") or "", fact.get("subject") or ""):
            for eq in re.findall(r"\b[A-Za-z]{2,6}-\d{2,6}\b", str(field_val)):
                eq_up = eq.upper()
                if eq_up not in codes and eq_up not in models:
                    models.append(eq_up)
        return tuple(codes), tuple(models)

    _GENERIC_SHORTLIST_BIGRAMS = frozenset({
        "项目", "工程", "系统", "平台", "环境", "生产", "测试", "预发", "线上",
        "服务", "务器", "主机", "设备", "集群", "网关", "二期", "一期", "三期",
    })

    def _build_shortlist_index(self, all_targets, evo):
        by_init = {}
        gram_to_inits = {}
        pinyin_to_inits = {}
        skel_to_inits = {}
        has_py = evo is not None and hasattr(evo, "toneless_pinyin_variants")
        has_sk = evo is not None and hasattr(evo, "phonetic_skeleton_variants")
        stop_bg = self._GENERIC_SHORTLIST_BIGRAMS

        def _index_surface(surface, init_id):
            s = folded(str(surface or "")).strip()
            if len(s) < 2:
                return
            for run in re.findall(r"[\u4e00-\u9fff]{2,16}", s):
                for idx in range(len(run) - 1):
                    bg = run[idx:idx + 2]
                    if bg not in stop_bg:
                        gram_to_inits.setdefault(bg, set()).add(init_id)
            for asc in re.findall(r"[a-z0-9_-]{2,24}", s):
                gram_to_inits.setdefault(asc, set()).add(init_id)
                if len(asc) >= 3:
                    gram_to_inits.setdefault(asc[:3], set()).add(init_id)

        seen_init_names = set()
        for tgt in all_targets:
            iid = tgt.initiative_id
            if not iid:
                continue
            by_init.setdefault(iid, []).append(tgt)
            _index_surface(tgt.initiative_name, iid)
            for al in tgt.confirmed_aliases or ():
                _index_surface(al, iid)
            for bc in tgt.business_codes or ():
                _index_surface(bc, iid)
            name_key = (iid, tgt.initiative_name)
            if tgt.initiative_name and name_key not in seen_init_names:
                seen_init_names.add(name_key)
                cached_ph = self._phonetic_cache.get(tgt.initiative_name)
                if cached_ph is None:
                    pys = tuple(evo.toneless_pinyin_variants(tgt.initiative_name, max_variants=4)) if has_py else ()
                    sks = tuple(evo.phonetic_skeleton_variants(tgt.initiative_name, max_variants=4)) if has_sk else ()
                    if len(self._phonetic_cache) >= 2048:
                        self._phonetic_cache.clear()
                    cached_ph = (pys, sks)
                    self._phonetic_cache[tgt.initiative_name] = cached_ph
                for py in cached_ph[0]:
                    pinyin_to_inits.setdefault(py, set()).add(iid)
                for sk in cached_ph[1]:
                    skel_to_inits.setdefault(sk, set()).add(iid)

        return {
            "by_init": by_init,
            "gram_to_inits": gram_to_inits,
            "pinyin_to_inits": pinyin_to_inits,
            "skel_to_inits": skel_to_inits,
        }

    @staticmethod
    def _shortlist_lookup_targets(shortlist_index, texts, evo):
        """O(utterance_len) lossless shortlist preserving all exact, alias, code, context, and homophone-colliding targets."""
        by_init = shortlist_index["by_init"]
        if len(by_init) <= 12:
            out = []
            for group in by_init.values():
                out.extend(group)
            return out

        gram_to_inits = shortlist_index["gram_to_inits"]
        pinyin_to_inits = shortlist_index["pinyin_to_inits"]
        skel_to_inits = shortlist_index["skel_to_inits"]
        has_py = evo is not None and hasattr(evo, "toneless_pinyin_variants")
        has_sk = evo is not None and hasattr(evo, "phonetic_skeleton_variants")

        candidate_inits = set()
        cjk_grams_for_phonetic = set()

        for raw_txt in texts:
            if not raw_txt:
                continue
            s = folded(str(raw_txt))
            for run in re.findall(r"[\u4e00-\u9fff]{2,20}", s):
                rlen = len(run)
                for idx in range(rlen - 1):
                    bg = run[idx:idx + 2]
                    hits = gram_to_inits.get(bg)
                    if hits:
                        candidate_inits.update(hits)
                    for glen in (2, 3, 4):
                        if idx + glen <= rlen:
                            cjk_grams_for_phonetic.add(run[idx:idx + glen])
            for asc in re.findall(r"[a-z0-9_-]{2,24}", s):
                hits = gram_to_inits.get(asc)
                if hits:
                    candidate_inits.update(hits)
                if len(asc) >= 3:
                    hits3 = gram_to_inits.get(asc[:3])
                    if hits3:
                        candidate_inits.update(hits3)
                if len(asc) >= 4 and asc.isalpha():
                    py_hits = pinyin_to_inits.get(asc)
                    if py_hits:
                        candidate_inits.update(py_hits)

        if (pinyin_to_inits or skel_to_inits) and cjk_grams_for_phonetic:
            for gram in cjk_grams_for_phonetic:
                if has_py and pinyin_to_inits:
                    for py in evo.toneless_pinyin_variants(gram, max_variants=4):
                        py_hits = pinyin_to_inits.get(py)
                        if py_hits:
                            candidate_inits.update(py_hits)
                if has_sk and skel_to_inits:
                    for sk in evo.phonetic_skeleton_variants(gram, max_variants=4):
                        sk_hits = skel_to_inits.get(sk)
                        if sk_hits:
                            candidate_inits.update(sk_hits)

        if not candidate_inits:
            return []
        out = []
        for iid in candidate_inits:
            out.extend(by_init.get(iid, ()))
        return out

    @staticmethod
    def _referenced_segments_signature_in(db, project):
        row = db.execute(
            """SELECT COUNT(*), COALESCE(SUM(m.event_seq), 0), COALESCE(SUM(m.text_len), 0)
               FROM wb_business_memory_seg_ref AS r
               JOIN wb_segment_meta AS m
                 ON m.id = (r.meeting_id || ':' || r.segment_id)
               WHERE r.project = ? AND r.segment_id != ? AND m.type = 'transcript.final' AND m.transcript_disputed = 0""",
            (project, _MEETING_REF_SENTINEL),
        ).fetchone()
        return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)) if row else (0, 0, 0)

    def _build_project_lookup_targets_in(
        self,
        db,
        project,
        config,
        *,
        recipient_id="",
        artifact=False,
        as_of=None,
        include_non_active=False,
        return_bundle=False,
    ):
        evo = self._load_evolution_module()
        if evo is None or not hasattr(evo, "LookupTarget"):
            empty_bundle = {
                "active_targets": (),
                "all_targets": (),
                "target_meta": {},
                "src_invalid_map": {},
                "neg_bindings": (),
                "shortlist_active": {"by_init": {}, "gram_to_inits": {}, "pinyin_to_inits": {}, "skel_to_inits": {}},
                "shortlist_all": {"by_init": {}, "gram_to_inits": {}, "pinyin_to_inits": {}, "skel_to_inits": {}},
            }
            return empty_bundle if return_bundle else ([], {})

        eff_day = self._date_prefix(as_of, _today())
        self.store.sync_external_version()
        cur_ext = getattr(self.store, "external_version", 0)
        bm_epoch = self._hotwords_epoch(db, for_cache=True)
        has_dirty_seg = (
            db.execute("SELECT 1 FROM wb_business_memory_seg_ref_dirty LIMIT 1").fetchone() is not None
            if bm_epoch is not None
            else True
        )
        invariant_key = (
            project,
            bool(self._memory_evolution_enabled()),
            config.get("epoch", ""),
            config.get("memory_revision", ""),
            config.get("artifact_grant", ""),
            bool(config.get("enabled")),
            bool(config.get("cross_meeting_assist")),
            recipient_id or "",
            bool(artifact),
            eff_day,
        )
        if bm_epoch is not None and not has_dirty_seg:
            with self._lookup_target_cache_lock:
                cached_entry = self._lookup_target_cache.get(invariant_key)
            if cached_entry is not None:
                c_bm_epoch, c_ext, c_ref_sig, cached_bundle = cached_entry
                if c_bm_epoch == bm_epoch and c_ext == cur_ext:
                    if return_bundle:
                        return cached_bundle
                    chosen = cached_bundle["all_targets"] if include_non_active else cached_bundle["active_targets"]
                    return list(chosen), cached_bundle["target_meta"]

        antecedents = self.list_v10_antecedents(db, project, config=config, as_of=eff_day, artifact=artifact)
        v11_facts = self._valid_project_v11_facts(
            db, project, config, artifact=artifact, include_incomplete=(not artifact),
        )
        retired_map = self._retired_controls(db, project)
        src_invalid_map = self._source_invalidated_map_in(db, project)
        neg_bindings = tuple(self._load_negative_bindings_in(db, project, evo=evo))

        v10_slot_override = {}
        ant_by_id = {a["id"]: a for a in antecedents}
        v11_slots_by_eas = {}
        for f in v11_facts:
            n_asp = self._normalize_aspect_slot(f.get("aspect_key"))
            n_scp = self._normalize_scope_slot(f.get("scope", ""))
            f_slot = (self._slot_issue_key_for_v11_fact(f), n_asp, n_scp)
            e_root = self._normalize_entity_root(f.get("initiative") or f.get("subject"))
            if e_root != "unassigned":
                v11_slots_by_eas.setdefault((e_root, n_asp, n_scp), set()).add(f_slot)
            for ch in f.get("changes") or ():
                tid = ch.get("target")
                if tid and tid in ant_by_id:
                    v10_slot_override[tid] = f_slot

        buckets = {}
        for a in antecedents:
            slot = v10_slot_override.get(a["id"])
            if slot is None:
                e_root = self._normalize_entity_root(a["subject"])
                matching_v11_slots = v11_slots_by_eas.get((e_root, a["aspect_key"], a["scope_slot"]))
                if matching_v11_slots and len(matching_v11_slots) == 1:
                    slot = next(iter(matching_v11_slots))
                else:
                    slot = (a["issue_slot"], a["aspect_key"], a["scope_slot"])
            buckets.setdefault(slot, {"antecedents": [], "facts": []})["antecedents"].append(a)
        for f in v11_facts:
            slot = (
                self._slot_issue_key_for_v11_fact(f),
                self._normalize_aspect_slot(f.get("aspect_key")),
                self._normalize_scope_slot(f.get("scope", "")),
            )
            buckets.setdefault(slot, {"antecedents": [], "facts": []})["facts"].append(f)

        active_targets = []
        all_targets = []
        target_meta = {}
        fact_by_id = {f["id"]: f for f in v11_facts}

        def _make_v11_lt(f, slot, val_override=None, vid_override=None):
            quals = []
            if hasattr(evo, "Qualifier"):
                for q in f.get("qualifiers") or ():
                    if isinstance(q, dict) and q.get("text"):
                        try:
                            quals.append(evo.Qualifier(
                                role=q.get("role", "requirement"),
                                text=q["text"],
                                evidence_ids=tuple(str(x) for x in (q.get("evidence_ids") or ())),
                            ))
                        except Exception:
                            pass
            init_name = f.get("initiative") or f.get("subject") or ""
            init_id = f.get("initiative_id") or self._normalize_entity_root(init_name)
            b_codes, eq_models = self._extract_lookup_codes_and_models(f)
            # Collect confirmed aliases across all facts in this slot so later replacements inherit confirmed initiative/issue aliases.
            slot_aliases = list(dict.fromkeys(
                al
                for sf in buckets[slot]["facts"]
                for al in (sf.get("aliases") or ())
                if isinstance(al, str) and al
            ))
            raw_issue = f.get("issue_id") or slot[0]
            uniq_tid = f"{raw_issue}@{slot[2]}" if slot[2] else raw_issue
            val_text = val_override if val_override is not None else (f.get("value") or "")
            # Inherit unit from slot lineage if modifier fact (e.g. revoke) had empty unit
            raw_unit = f.get("unit") or next((sf.get("unit") for sf in buckets[slot]["facts"] if sf.get("unit")), "")
            return evo.LookupTarget(
                target_id=uniq_tid,
                project_id=project,
                initiative_id=init_id,
                initiative_name=init_name,
                issue_id=raw_issue,
                subject=f.get("subject") or init_name,
                aspect_key=slot[1],
                scope=f.get("scope") or "",
                action=str(f.get("action") or raw_issue or ""),
                confirmed_aliases=tuple(slot_aliases),
                business_codes=b_codes,
                equipment_models=eq_models,
                unit=self._normalize_v11_unit(raw_unit, val_text),
                value=val_text,
                numeric_value=f.get("numeric_value"),
                qualifiers=tuple(quals),
                modality="confirmed",
                writer_pipeline=V11_REVIEW_PIPELINE,
                target_version_id=vid_override or f["id"],
                last_active_at=f.get("occurred_at") or f.get("effective_from") or "",
                known_at=f.get("known_at"),
                recipient_ids=(f.get("recipient_id"),) if f.get("recipient_id") else ((recipient_id,) if recipient_id else ()),
                source_version=int(f.get("version") or 1),
            )

        for slot, items in buckets.items():
            resolved = self._settle_slot_items(
                antecedents=items["antecedents"],
                facts=items["facts"],
                retired_map=retired_map,
                eff_day=eff_day,
                slot_key=slot,
            )
            st = resolved.get("status")
            active = resolved.get("active")
            if st == "active" and active:
                aid = active["id"]
                if active["generation"] == "v11" and aid in fact_by_id:
                    f = fact_by_id[aid]
                    lt = _make_v11_lt(f, slot, val_override=f.get("value") or active["text"], vid_override=aid)
                    active_targets.append(lt)
                    all_targets.append(lt)
                    target_meta[aid] = {
                        "version": int(f.get("version") or 1),
                        "generation": "v11",
                        "resolved": resolved,
                        "fact": f,
                        "slot": slot,
                    }
                elif active["generation"] == "v10" and aid in ant_by_id:
                    a = ant_by_id[aid]
                    init_name = a["subject"]
                    init_id = self._normalize_entity_root(init_name)
                    figs = sorted(_extract_figures(a["text"]))
                    num_val = float(figs[0]) if len(figs) == 1 and re.fullmatch(r"\d+(?:\.\d+)?", figs[0]) else None
                    if num_val is not None and num_val.is_integer():
                        num_val = int(num_val)
                    uniq_tid = f"{slot[0]}@{slot[2]}" if slot[2] else slot[0]
                    lt = evo.LookupTarget(
                        target_id=uniq_tid,
                        project_id=project,
                        initiative_id=init_id,
                        initiative_name=init_name,
                        issue_id=slot[0],
                        subject=a["subject"],
                        aspect_key=slot[1],
                        scope=a["scope"] or "",
                        action=slot[0],
                        confirmed_aliases=tuple(a.get("aliases") or ()),
                        unit=self._normalize_v11_unit("", a["text"]) if num_val is not None else "",
                        value=a["text"],
                        numeric_value=num_val,
                        modality="confirmed",
                        writer_pipeline=REVIEW_PIPELINE,
                        target_version_id=aid,
                        last_active_at=a.get("effective_on") or "",
                        recipient_ids=(recipient_id,) if recipient_id else (),
                        source_version=int(a.get("version") or 1),
                    )
                    active_targets.append(lt)
                    all_targets.append(lt)
                    target_meta[aid] = {
                        "version": int(a.get("version") or 1),
                        "generation": "v10",
                        "resolved": resolved,
                        "antecedent": a,
                        "slot": slot,
                    }
            elif st in {"conflict", "revoked", "suspended", "incomplete_evidence_suspended"} and items["facts"]:
                # Retain non-active slots in `all_targets` so sibling sub-scopes (M28 disputed dr_site vs core_network)
                # and revoked plans (M26) participate in same-initiative disambiguation instead of leaking cross-slot!
                rep_fact = (
                    resolved.get("revoking_fact")
                    or resolved.get("suspended_fact")
                    or items["facts"][-1]
                )
                vid = f"nonactive:{slot[0]}:{slot[1]}:{slot[2]}:{rep_fact['id']}"
                lt = _make_v11_lt(rep_fact, slot, val_override=rep_fact.get("value") or "", vid_override=vid)
                all_targets.append(lt)
                target_meta[vid] = {
                    "version": int(rep_fact.get("version") or 1),
                    "generation": "v11",
                    "resolved": resolved,
                    "fact": rep_fact,
                    "slot": slot,
                }

        bundle = {
            "active_targets": tuple(active_targets),
            "all_targets": tuple(all_targets),
            "target_meta": target_meta,
            "src_invalid_map": src_invalid_map,
            "neg_bindings": neg_bindings,
            "shortlist_active": self._build_shortlist_index(active_targets, evo),
            "shortlist_all": self._build_shortlist_index(all_targets, evo),
        }
        if bm_epoch is not None and not has_dirty_seg:
            ref_sig = self._referenced_segments_signature_in(db, project)
            with self._lookup_target_cache_lock:
                self._lookup_target_cache.pop(invariant_key, None)
                while len(self._lookup_target_cache) >= 16:
                    self._lookup_target_cache.pop(next(iter(self._lookup_target_cache)))
                self._lookup_target_cache[invariant_key] = (bm_epoch, cur_ext, ref_sig, bundle)

        if return_bundle:
            return bundle
        chosen = bundle["all_targets"] if include_non_active else bundle["active_targets"]
        return list(chosen), target_meta

    _POLICY_OPPOSITE_PAIRS = (
        ("单人", "双人"),
        ("自动放行", "人工复核"),
        ("自动审核", "人工复核"),
        ("中午", "凌晨"),
        ("白天", "凌晨"),
        ("白天", "夜间"),
    )

    @classmethod
    def _classify_utterance_alert(cls, utterance_text, target_info):
        """Fast local signal classifier for in-meeting candidate screening (< 1 ms)."""
        u_fold = folded(utterance_text or "")
        if not u_fold:
            return None
        fact = target_info.get("fact")
        ant = target_info.get("antecedent")
        active_text = (fact.get("value") if fact else None) or (ant.get("text") if ant else "") or ""
        a_fold = folded(active_text)
        active_figs = _extract_figures(active_text)
        u_figs = _extract_figures(u_fold)
        if fact and fact.get("numeric_value") is not None:
            nv = fact["numeric_value"]
            nv_str = str(int(nv)) if float(nv).is_integer() else str(nv)
            active_figs = {nv_str} | active_figs
        if u_figs and active_figs and u_figs != active_figs and not u_figs.issubset(active_figs):
            return "numeric_diff"
        u_pcts = extract_percentages(utterance_text or "")
        a_pcts = extract_percentages(active_text)
        if u_pcts and a_pcts and u_pcts != a_pcts:
            return "numeric_diff"
        for left, right in cls._POLICY_OPPOSITE_PAIRS:
            if (left in u_fold and right in a_fold and right not in u_fold) or (
                right in u_fold and left in a_fold and left not in u_fold
            ):
                return "decision_reversal"
        if bool(_NEGATED.search(u_fold)) != bool(_NEGATED.search(a_fold)):
            if any(tok in u_fold for tok in ("不用", "取消", "不再", "改回", "改为", "改成", "推翻", "作废")):
                return "decision_reversal"
        if fact and fact.get("qualifiers"):
            missing_quals = [
                q.get("text", "")
                for q in fact["qualifiers"]
                if isinstance(q, dict)
                and q.get("role") not in {"contract", "exclusion", "exemption_scope"}
                and q.get("text")
                and not any(
                    neg_p in folded(str(q["text"]))
                    for neg_p in ("不适用", "无需", "不含", "免除", "不需要", "不用附")
                )
                and not any(term in u_fold for term in _recall_query_terms(folded(q["text"])))
            ]
            if missing_quals and any(
                tok in u_fold
                for tok in ("直接", "全部", "都按", "一律", "所有", "进场", "排期", "上线", "出厂", "只带", "仅带", "只附", "仅附", "放行")
            ):
                return "qualifier_omitted"
        if any(tok in u_fold for tok in ("改为", "改成", "改回", "调回", "调整为", "改到", "还是按", "变更为")):
            return "decision_reversal"
        return None

    @staticmethod
    def _is_utterance_explicitly_consistent(utterance_text, target_info):
        """Return True when the utterance explicitly states the active value and omits no required qualifiers."""
        u_fold = folded(utterance_text or "")
        if not u_fold:
            return False
        fact = target_info.get("fact")
        ant = target_info.get("antecedent")
        active_val = folded(str((fact.get("value") if fact else None) or (ant.get("text") if ant else "") or "")).strip()
        if len(active_val) < 2 or active_val not in u_fold:
            return False
        idx = u_fold.find(active_val)
        prefix = u_fold[max(0, idx - 4):idx]
        if any(neg in prefix for neg in ("不", "别", "莫", "取消", "作废")):
            return False
        if fact and fact.get("qualifiers"):
            for q in fact["qualifiers"]:
                if not isinstance(q, dict) or not q.get("text"):
                    continue
                if q.get("role") in {"contract", "exclusion", "exemption_scope"}:
                    continue
                q_fold = folded(str(q["text"]))
                if any(neg_p in q_fold for neg_p in ("不适用", "无需", "不含", "免除", "不需要", "不用附")):
                    continue
                if not any(term in u_fold for term in _recall_query_terms(q_fold)):
                    return False
        return True

    @staticmethod
    def _resolve_utterance_target_date(utterance_text, base_as_of):
        """Extract explicit future execution date from an utterance (e.g. '1月6日...排期' during a Dec 29 meeting)."""
        if not utterance_text or not base_as_of or len(base_as_of) < 10:
            return base_as_of
        u_str = str(utterance_text)
        iso_m = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", u_str)
        if iso_m:
            cand = f"{iso_m.group(1)}-{iso_m.group(2)}-{iso_m.group(3)}"
            if cand >= base_as_of:
                return cand
        md_m = re.search(r"(?<![上昨前去]年)(?<!上次)(?<!之前)(?<!此前)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", u_str)
        if md_m:
            try:
                b_year, b_month, b_day = int(base_as_of[:4]), int(base_as_of[5:7]), int(base_as_of[8:10])
                m_val, d_val = int(md_m.group(1)), int(md_m.group(2))
                if 1 <= m_val <= 12 and 1 <= d_val <= 31:
                    t_year = b_year + 1 if (m_val, d_val) < (b_month, b_day) else b_year
                    return f"{t_year:04d}-{m_val:02d}-{d_val:02d}"
            except ValueError:
                pass
        return base_as_of

    @staticmethod
    def _is_subscope_exception_applicable(utterance_text, fact, slot_scope):
        """Verify an `is_exception=True` sub-scope rule actually matches the sub-group named in the utterance."""
        if not fact or not fact.get("is_exception") or not slot_scope:
            return True
        u_fold = folded(utterance_text or "")
        raw_scope = folded(str(fact.get("scope") or "")).strip()
        if raw_scope and len(raw_scope) >= 2 and raw_scope in u_fold:
            return True
        init_fold = folded(str(fact.get("initiative") or fact.get("subject") or "")).strip()
        markers = set()
        for q in fact.get("qualifiers") or ():
            if isinstance(q, dict) and q.get("role") == "exemption_scope" and q.get("text"):
                qt = folded(str(q["text"]))
                if init_fold:
                    qt = qt.replace(init_fold, " ")
                for sw in ("仅限", "豁免", "期间", "临时", "适用", "范围", "12月", "11月", "1月"):
                    qt = qt.replace(sw, " ")
                for run in re.findall(r"[\u4e00-\u9fff]{2,8}", qt):
                    for idx in range(len(run) - 1):
                        markers.add(run[idx:idx + 2])
        if markers:
            return any(m in u_fold for m in markers)
        return False

    def _serialize_fact_source_refs_in(self, db, project, fact_or_ant, *, generation="v11"):
        refs = []
        if generation == "v11" and isinstance(fact_or_ant, dict):
            mid = fact_or_ant.get("meeting_id") or ""
            m = self._meeting(db, project, mid) if mid else None
            if (
                not m
                or m.get("state") != "ended"
                or m.get("mode") == "demo"
                or self.wb._is_meeting_local_only_active(m)
                or self.wb._has_unapproved_local_only_segments(m)
            ):
                return []
            s_row = self._read(db, _SOURCE, _entry_key(project, mid))
            if s_row and (s_row.get("excluded") or s_row.get("reopen_id")):
                return []
            m_title = m.get("title") or ""
            m_date = self._date_prefix(
                fact_or_ant.get("occurred_at") or m.get("occurred_at"),
                _today(m.get("created_at")),
            )
            for idx, ev in enumerate(fact_or_ant.get("evidence") or (), 1):
                if not isinstance(ev, dict):
                    continue
                sid = ev.get("segment_id") or ""
                seg = self._segment(db, mid, sid) if mid and sid else None
                if (
                    not seg
                    or seg.get("revision") != ev.get("revision")
                    or self.wb._is_local_only_restricted_segment(m, seg)
                ):
                    continue
                off, ln = int(ev.get("offset", 0)), int(ev.get("length", len(seg["text"])))
                if _token(seg["text"][off:off + ln]) != ev.get("quote_hash"):
                    continue
                refs.append({
                    "quote_id": f"{fact_or_ant['id']}:{ev.get('ref') or idx}",
                    "meeting_id": mid,
                    "meeting_title": m_title,
                    "date": m_date,
                    "segment_id": sid,
                    "revision": seg["revision"],
                    "speaker": ev.get("speaker") or seg.get("speaker") or "",
                    "quote": seg["text"][off:off + ln],
                })
        elif generation == "v10" and isinstance(fact_or_ant, dict):
            raw_entry = self._read(db, _ENTRY, _entry_key(project, fact_or_ant["id"])) or {}
            for g in raw_entry.get("groups") or ():
                if not isinstance(g, dict):
                    continue
                mid = g.get("meeting_id") or ""
                m = self._meeting(db, project, mid) if mid else None
                if (
                    not m
                    or m.get("state") != "ended"
                    or m.get("mode") == "demo"
                    or self.wb._is_meeting_local_only_active(m)
                    or self.wb._has_unapproved_local_only_segments(m)
                ):
                    continue
                for q in g.get("quotes") or ():
                    if not isinstance(q, dict) or not q.get("segment_id"):
                        continue
                    seg = self._resolve_meeting_segment_in(db, mid, q["segment_id"])
                    if (
                        not seg
                        or seg.get("revision") != q.get("revision")
                        or self.wb._is_local_only_restricted_segment(m, seg)
                    ):
                        continue
                    refs.append({
                        "quote_id": f"{fact_or_ant['id']}:{q['segment_id']}",
                        "meeting_id": mid,
                        "meeting_title": m.get("title", ""),
                        "date": _today(m.get("created_at")),
                        "segment_id": q["segment_id"],
                        "revision": seg["revision"],
                        "speaker": seg.get("speaker") or "",
                        "quote": q.get("quote") or seg["text"][:240],
                    })
            if (
                not refs
                and raw_entry.get("status") == "active"
                and raw_entry.get("origin") in {"manual", "corrected"}
                and raw_entry.get("text")
            ):
                refs.append({
                    "quote_id": f"{fact_or_ant['id']}:manual",
                    "meeting_id": "",
                    "meeting_title": "本人保存的业务记忆",
                    "date": raw_entry.get("effective_on") or "",
                    "segment_id": "",
                    "revision": int(raw_entry.get("version") or 1),
                    "speaker": "本人",
                    "quote": raw_entry["text"],
                })
        return refs

    def _is_reminder_ignored_in(self, db, project, meeting_id, issue_id, aspect_key, active_version, alert_kind=""):
        exact_key = f"{project}:ignore:{meeting_id}:{issue_id}:{aspect_key}:{active_version}:{alert_kind}"
        any_key = f"{project}:ignore:{meeting_id}:{issue_id}:{aspect_key}:{active_version}:*"
        return bool(self._read(db, _CONTROL, exact_key) or self._read(db, _CONTROL, any_key))

    def screen_in_meeting_candidates(self, actor, meeting_id, recent_segments, recipient_id=None):
        """Read-only fast screen (p95 <= 15 ms, zero write lock) for in-meeting difference detection (§06.1 / §09.1)."""
        if not self._memory_evolution_enabled():
            return None
        rid = self._extract_recipient_id(recipient_id)
        with self.store.read_transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            if self._is_restore_fenced(db, project):
                return None
            meeting = self._meeting(db, project, meeting_id)
            if not meeting or meeting.get("mode") == "demo" or meeting.get("display_shared"):
                return None
            source_row = self._read(db, _SOURCE, _entry_key(project, meeting_id))
            if source_row and source_row.get("excluded"):
                return None
            config = self._config(db, project)
            if not config.get("enabled") or not config.get("cross_meeting_assist"):
                return None
            eff_caps = self._effective_v31_capabilities(config)
            auth_local = bool(eff_caps.get("in_meeting_local"))
            local_only_blocked = (
                self.wb._is_meeting_local_only_active(meeting)
                or self.wb._has_unapproved_local_only_segments(meeting)
            )
            auth_model = bool(
                eff_caps.get("in_meeting_model")
                and not local_only_blocked
                and self._current_model_allowed(db, meeting)
                and rid
                and config.get("recipient_id") == rid
            )
            if not auth_local and not auth_model:
                return None

            final_segs = []
            for seg in recent_segments or ():
                if not isinstance(seg, dict):
                    continue
                if seg.get("type", "transcript.final") != "transcript.final" or seg.get("transcript_disputed"):
                    continue
                if not auth_local and self.wb._is_local_only_restricted_segment(meeting, seg):
                    continue
                text = str(seg.get("text") or "").strip()
                if text:
                    final_segs.append(seg)
            if not final_segs:
                return None

            # Any restricted segment in the current turn blocks model dispatch while keeping local screening intact!
            latest = final_segs[-1]
            if self.wb._is_local_only_restricted_segment(meeting, latest):
                auth_model = False
                if not auth_local:
                    return None

            evo = self._load_evolution_module()
            base_as_of = self._date_prefix(
                meeting.get("occurred_at") if meeting.get("time_trusted") else None, _today(),
            )
            meeting_as_of = self._resolve_utterance_target_date(str(latest.get("text") or ""), base_as_of)
            bundle = self._build_project_lookup_targets_in(
                db,
                project,
                config,
                recipient_id=rid or config.get("recipient_id", ""),
                as_of=meeting_as_of,
                include_non_active=True,
                return_bundle=True,
            )
            all_targets = bundle["all_targets"]
            target_meta = bundle["target_meta"]
            if not all_targets or evo is None or not hasattr(evo, "select_candidates"):
                return {
                    "authorized_local": auth_local,
                    "authorized_model": auth_model,
                    "auth_epoch": config.get("epoch", ""),
                    "initiative_id": None,
                    "candidates": [],
                }

            src_invalid_map = bundle["src_invalid_map"]
            neg_bindings = bundle["neg_bindings"]
            prior_turns = []
            shortlist_texts = [str(latest.get("text") or "")]
            if hasattr(evo, "TopicTurn"):
                title = str(meeting.get("title") or "").strip()
                if title:
                    prior_turns.append(evo.TopicTurn(segment_id="__title__", text=title, timestamp_seconds=0.0))
                    shortlist_texts.append(title)
                for pseg in final_segs[:-1][-8:]:
                    p_txt = str(pseg.get("text") or "")
                    ts_sec = float(pseg.get("audio_end_ms") or pseg.get("audio_start_ms") or 0) / 1000.0
                    prior_turns.append(evo.TopicTurn(
                        segment_id=str(pseg.get("segment_id") or pseg.get("id") or ""),
                        text=p_txt,
                        timestamp_seconds=ts_sec,
                        speaker=pseg.get("speaker"),
                    ))
                    shortlist_texts.append(p_txt)

            shortlisted_targets = self._shortlist_lookup_targets(bundle["shortlist_all"], shortlist_texts, evo)
            if not shortlisted_targets:
                return {
                    "authorized_local": auth_local,
                    "authorized_model": auth_model,
                    "auth_epoch": config.get("epoch", ""),
                    "initiative_id": None,
                    "candidates": [],
                }

            cur_ts_sec = float(latest.get("audio_end_ms") or latest.get("audio_start_ms") or 0) / 1000.0
            latest_txt = str(latest.get("text") or "")
            selection = evo.select_candidates(
                latest_txt,
                shortlisted_targets,
                project_id=project,
                prior_turns=prior_turns,
                current_timestamp_seconds=cur_ts_sec if cur_ts_sec > 0 else None,
                recipient_id=rid or config.get("recipient_id"),
                negative_bindings=neg_bindings,
                feature_key=self._opaque_feature_key(latest_txt),
                segment_id=str(latest.get("segment_id") or latest.get("id") or ""),
            )
            # Proactive in-meeting reminders require exact single-initiative resolution (§05.2 / M03–M06).
            if (
                selection.initiative_level != "exact"
                or not selection.initiative_id
                or selection.mixed_initiatives
            ):
                return {
                    "authorized_local": auth_local,
                    "authorized_model": auth_model,
                    "auth_epoch": config.get("epoch", ""),
                    "initiative_id": None,
                    "candidates": [],
                }

            active_rems = self._active_meeting_reminders_in(db, project, meeting_id)
            active_dedup_keys = {r.get("dedup_key") for r in active_rems}
            latest_text = str(latest.get("text") or "")
            u_fold = folded(latest_text)

            # Pre-check if any active sub-scope exception (`is_exception=True`) explicitly applies to this utterance;
            # if so, shadow the general base rule for `(issue_id, aspect_key)` during the exemption window!
            shadowed_general_issues = set()
            for hit in selection.matched:
                if hit.initiative_level != "exact":
                    continue
                meta = target_meta.get(hit.target.target_version_id)
                if not meta:
                    continue
                f_obj = meta.get("fact")
                slot = meta["slot"]
                if (
                    meta["resolved"].get("status") == "active"
                    and f_obj
                    and f_obj.get("is_exception")
                    and slot[2]
                    and self._is_subscope_exception_applicable(latest_text, f_obj, slot[2])
                ):
                    shadowed_general_issues.add((slot[0], slot[1]))

            candidates = []
            seen_slots = set()
            for hit in selection.matched:
                if hit.initiative_level != "exact":
                    continue
                vid = hit.target.target_version_id
                meta = target_meta.get(vid)
                if not meta:
                    continue
                slot = meta["slot"]
                if slot in seen_slots or slot in src_invalid_map:
                    continue
                f_obj = meta.get("fact")
                if f_obj and f_obj.get("is_exception") and slot[2]:
                    if not self._is_subscope_exception_applicable(latest_text, f_obj, slot[2]):
                        continue
                elif slot[2] == "" and (slot[0], slot[1]) in shadowed_general_issues:
                    continue

                resolved = meta["resolved"]
                r_status = resolved.get("status")
                # M28 / M04 / M25: Non-active disputed/suspended/incomplete slots intercept the utterance for this slot
                # and stay strictly silent (preventing cross-slot false alarms on sibling issues!).
                if r_status in {"conflict", "suspended", "incomplete_evidence_suspended", "history_only", "proposed_only", "empty"}:
                    seen_slots.add(slot)
                    continue

                if r_status == "revoked":
                    rev_fact = resolved.get("revoking_fact") or f_obj
                    if not rev_fact:
                        seen_slots.add(slot)
                        continue
                    has_exec_push = any(
                        tok in u_fold
                        for tok in ("打过去", "打款", "下单", "付款", "采购", "发招标", "签字", "放行", "上线", "排期", "执行", "推进")
                    )
                    if not has_exec_push:
                        seen_slots.add(slot)
                        continue
                    seen_slots.add(slot)
                    source_refs = self._serialize_fact_source_refs_in(db, project, rev_fact, generation="v11")
                    if not source_refs:
                        continue
                    rev_ver = int(rev_fact.get("version") or 1)
                    eff_alert = "decision_reversal"
                    dedup_key = f"{meeting_id}:{slot[0]}:{slot[1]}:{rev_ver}:{eff_alert}"
                    suppressed = (
                        dedup_key in active_dedup_keys
                        or self._is_reminder_ignored_in(
                            db, project, meeting_id, slot[0], slot[1], rev_ver, eff_alert,
                        )
                    )
                    minimal_fact = {
                        "version_id": rev_fact["id"],
                        "version": rev_ver,
                        "generation": "v11",
                        "subject": hit.target.subject,
                        "aspect_key": slot[1],
                        "scope": hit.target.scope,
                        "value": rev_fact.get("value") or "已作废",
                        "numeric_value": None,
                        "unit": hit.target.unit,
                        "qualifiers": [],
                        "effective_on": self._date_prefix(rev_fact.get("effective_from") or rev_fact.get("occurred_at"), ""),
                    }
                    candidates.append({
                        "issue_id": slot[0],
                        "aspect_key": slot[1],
                        "scope": hit.target.scope,
                        "initiative_id": hit.target.initiative_id,
                        "initiative_name": hit.target.initiative_name,
                        "match_level": "exact",
                        "active_id": rev_fact["id"],
                        "active_version": rev_ver,
                        "resolved_state": "revoked",
                        "alert_kind": eff_alert,
                        "has_local_diff_signal": True,
                        "conflict_detected": True,
                        "require_model_refinement": bool(auth_model),
                        "minimal_facts": [minimal_fact],
                        "source_refs": source_refs,
                        "already_suppressed": suppressed,
                    })
                    continue

                active = resolved.get("active")
                if r_status != "active" or not active:
                    continue
                alert_kind = self._classify_utterance_alert(latest_text, meta)
                if alert_kind is None and self._is_utterance_explicitly_consistent(latest_text, meta):
                    seen_slots.add(slot)
                    continue
                # Unique single-issue exact initiative match with clear local diff can proceed even when aspect synonyms didn't hit
                single_slot_for_init = sum(1 for h in selection.matched if h.target.initiative_id == selection.initiative_id) == 1
                if hit.level != "exact" and not (single_slot_for_init and alert_kind is not None):
                    continue
                if alert_kind is None and not auth_model:
                    continue
                seen_slots.add(slot)
                eff_alert = alert_kind or "candidate_check"
                source_obj = f_obj or meta.get("antecedent")
                source_refs = self._serialize_fact_source_refs_in(
                    db, project, source_obj, generation=meta["generation"],
                )
                if not source_refs:
                    continue
                dedup_key = f"{meeting_id}:{slot[0]}:{slot[1]}:{active['version']}:{eff_alert}"
                suppressed = (
                    dedup_key in active_dedup_keys
                    or self._is_reminder_ignored_in(
                        db, project, meeting_id, slot[0], slot[1], active["version"], eff_alert,
                    )
                )
                local_unambiguous_push = bool(
                    alert_kind == "numeric_diff"
                    and hit.target.numeric_value is not None
                    and any(tok in u_fold for tok in ("排期", "准备", "部署", "下单", "采购", "走流程", "发版", "执行", "推进", "就按", "直接按"))
                )
                minimal_fact = {
                    "version_id": active["id"],
                    "version": active["version"],
                    "generation": meta["generation"],
                    "subject": hit.target.subject,
                    "aspect_key": slot[1],
                    "scope": hit.target.scope,
                    "value": hit.target.value,
                    "numeric_value": hit.target.numeric_value,
                    "unit": hit.target.unit,
                    "qualifiers": [
                        {"role": q.role, "text": q.text}
                        for q in (hit.target.qualifiers or ())
                    ],
                    "effective_on": active.get("effective_on", ""),
                }
                candidates.append({
                    "issue_id": slot[0],
                    "aspect_key": slot[1],
                    "scope": hit.target.scope,
                    "initiative_id": hit.target.initiative_id,
                    "initiative_name": hit.target.initiative_name,
                    "match_level": "exact",
                    "active_id": active["id"],
                    "active_version": active["version"],
                    "resolved_state": resolved["status"],
                    "alert_kind": eff_alert,
                    "has_local_diff_signal": alert_kind is not None,
                    "conflict_detected": alert_kind is not None,
                    "require_model_refinement": bool(auth_model and not local_unambiguous_push),
                    "minimal_facts": [minimal_fact],
                    "source_refs": source_refs,
                    "already_suppressed": suppressed,
                })

            return {
                "authorized_local": auth_local,
                "authorized_model": auth_model,
                "auth_epoch": config.get("epoch", ""),
                "initiative_id": selection.initiative_id,
                "candidates": candidates,
            }

    def _active_meeting_reminders_in(self, db, project, meeting_id):
        prefix = f"{project}:reminder:{meeting_id}:"
        upper = f"{project}:reminder:{meeting_id};"
        out = []
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ):
            doc = json.loads(raw)
            if doc.get("status") == "active":
                out.append(doc)
        out.sort(key=lambda r: (-float(r.get("published_at") or 0), r.get("id", "")))
        return out

    def publish_in_meeting_reminder(self, actor, meeting_id, reminder_payload):
        """Re-verify auth, segment revision, active decision version, ignore/wrong_link, and max-1 on-screen reminder (§08.2)."""
        if not self._memory_evolution_enabled():
            return {"published": False, "reason": "evolution_disabled"}
        require(isinstance(reminder_payload, dict), "reminder_payload must be a dict", 400)
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            if self._is_restore_fenced(db, project):
                return {"published": False, "reason": "restore_fenced"}
            meeting = self._meeting(db, project, meeting_id)
            if not meeting or meeting.get("state") != "active" or meeting.get("mode") == "demo":
                return {"published": False, "reason": "meeting_not_active"}
            if meeting.get("display_shared"):
                return {"published": False, "reason": "display_shared"}
            source_row = self._read(db, _SOURCE, _entry_key(project, meeting_id))
            if source_row and source_row.get("excluded"):
                return {"published": False, "reason": "meeting_excluded"}

            config = self._config(db, project)
            eff_caps = self._effective_v31_capabilities(config)
            if not config.get("enabled") or not config.get("cross_meeting_assist") or not eff_caps.get("in_meeting_local"):
                return {"published": False, "reason": "consent_or_capability_disabled"}
            expected_epoch = reminder_payload.get("auth_epoch")
            if expected_epoch and expected_epoch != config.get("epoch"):
                return {"published": False, "reason": "auth_epoch_changed"}
            if reminder_payload.get("used_model"):
                if (
                    not eff_caps.get("in_meeting_model")
                    or self.wb._is_meeting_local_only_active(meeting)
                    or self.wb._has_unapproved_local_only_segments(meeting)
                    or not self._current_model_allowed(db, meeting)
                ):
                    return {"published": False, "reason": "model_channel_blocked"}

            # Verify triggering utterance segment still exists at expected revision & not disputed/retracted (M13).
            trig_sid = reminder_payload.get("trigger_segment_id") or reminder_payload.get("segment_id")
            trig_rev = reminder_payload.get("trigger_revision") or reminder_payload.get("segment_revision")
            if trig_sid:
                cur_seg = self._resolve_meeting_segment_in(db, meeting_id, str(trig_sid))
                if not cur_seg:
                    return {"published": False, "reason": "trigger_segment_retracted_or_disputed"}
                if trig_rev is not None and int(cur_seg.get("revision") or 0) != int(trig_rev):
                    return {"published": False, "reason": "trigger_segment_revised"}
                if reminder_payload.get("used_model") and self.wb._is_local_only_restricted_segment(meeting, cur_seg):
                    return {"published": False, "reason": "restricted_segment"}

            issue_id = str(reminder_payload.get("issue_id") or "").strip()
            aspect_key = self._normalize_aspect_slot(reminder_payload.get("aspect_key") or "")
            scope = str(reminder_payload.get("scope") or "").strip()
            scope_slot = self._normalize_scope_slot(scope)
            require(bool(issue_id and aspect_key), "issue_id and aspect_key are required", 400)

            src_invalid_map = self._source_invalidated_map_in(db, project)
            if (issue_id, aspect_key, scope_slot) in src_invalid_map:
                return {"published": False, "reason": "source_invalidated"}

            base_as_of = self._date_prefix(
                meeting.get("occurred_at") if meeting.get("time_trusted") else None, _today(),
            )
            trig_text = (cur_seg or {}).get("text", "") if trig_sid else ""
            meeting_as_of = self._resolve_utterance_target_date(trig_text, base_as_of)
            resolved = self._resolve_issue_state_in(
                db, project, issue_id, aspect_key, scope, effective_at=meeting_as_of,
            )
            r_status = resolved.get("status")
            active = resolved.get("active")
            if r_status == "revoked" and resolved.get("revoking_fact"):
                rev_f = resolved["revoking_fact"]
                active = {
                    "id": rev_f["id"],
                    "version": int(rev_f.get("version") or 1),
                    "generation": "v11",
                    "text": "该事项此前已确认作废",
                }
            elif r_status != "active" or not active:
                return {"published": False, "reason": f"issue_not_active:{r_status}"}

            expected_active_id = reminder_payload.get("active_id")
            expected_ver = reminder_payload.get("active_version")
            if expected_active_id and active["id"] != expected_active_id:
                return {"published": False, "reason": "active_decision_changed"}
            if expected_ver is not None and int(active["version"]) != int(expected_ver):
                return {"published": False, "reason": "active_version_changed"}

            # Re-verify historical source quotes are still authorized and valid!
            if active["generation"] == "v11":
                src_doc = self._read(db, _FACT, _entry_key(project, active["id"]))
            else:
                src_doc = {"id": active["id"]}
            source_refs = self._serialize_fact_source_refs_in(
                db, project, src_doc, generation=active["generation"],
            )
            if not source_refs:
                return {"published": False, "reason": "historical_source_unavailable"}

            alert_kind = str(reminder_payload.get("alert_kind") or "numeric_diff").strip()
            if self._is_reminder_ignored_in(db, project, meeting_id, issue_id, aspect_key, active["version"], alert_kind):
                return {"published": False, "reason": "ignored_in_meeting"}

            neg_bindings = self._load_negative_bindings_in(db, project)
            raw_feat_key = str(reminder_payload.get("feature_key") or "").strip() or trig_text
            feat_key = self._opaque_feature_key(raw_feat_key)
            for nb in neg_bindings:
                if nb.wrong_target_id in {issue_id, active["id"]} and (
                    (nb.meeting_id == meeting_id and trig_sid and nb.segment_id == str(trig_sid))
                    or (feat_key and nb.feature_key == feat_key)
                ):
                    return {"published": False, "reason": "negative_binding_excluded"}

            dedup_key = f"{meeting_id}:{issue_id}:{aspect_key}:{active['version']}:{alert_kind}"
            prefix = f"{project}:reminder:{meeting_id}:"
            upper = f"{project}:reminder:{meeting_id};"
            existing_rows = [
                (row_id, json.loads(raw))
                for row_id, raw in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                    (_CONTROL, prefix, upper),
                )
            ]
            for _, ex in existing_rows:
                if ex.get("dedup_key") == dedup_key and ex.get("status") in {"active", "ignored"}:
                    return {"published": False, "reason": "duplicate", "reminder_id": ex["id"]}

            # Enforce at most 1 active highlighted reminder on screen per meeting (§08.2).
            now = time.time()
            for row_id, ex in existing_rows:
                if ex.get("status") == "active":
                    ex.update(status="superseded", retracted_reason="replaced_by_newer_reminder", retracted_at=now)
                    self.store._put(db, _CONTROL, row_id, ex)

            reminder_id = str(reminder_payload.get("id") or f"rem-{uuid4().hex[:12]}")
            title = str(reminder_payload.get("title") or ("该事项已作废" if r_status == "revoked" else "与上次定案不同")).strip()
            body = str(
                reminder_payload.get("body")
                or (
                    "此前记录显示该事项已撤销作废，请核实是否重新立项。"
                    if r_status == "revoked"
                    else f"上次定案：{active['text']} 这次要调整吗？"
                )
            ).strip()
            reminder_doc = {
                "id": reminder_id,
                "kind": "in_meeting_reminder",
                "project_id": project,
                "meeting_id": meeting_id,
                "issue_id": issue_id,
                "aspect_key": aspect_key,
                "scope": scope,
                "resolved_state": r_status,
                "effective_as_of": meeting_as_of,
                "active_id": active["id"],
                "active_version": active["version"],
                "active_generation": active["generation"],
                "alert_kind": alert_kind,
                "dedup_key": dedup_key,
                "title": title,
                "body": body,
                "visibility": "owner_only",
                "visibility_label": "仅本人可见",
                "trigger_segment_id": str(trig_sid) if trig_sid else None,
                "trigger_revision": int(trig_rev) if trig_rev is not None else None,
                "source_meeting_ids": sorted({r["meeting_id"] for r in source_refs if r.get("meeting_id")}),
                "source_refs": source_refs,
                "status": "active",
                "published_at": now,
            }
            self.store._put(db, _CONTROL, f"{project}:reminder:{meeting_id}:{reminder_id}", reminder_doc)
            self._bump_bm_epoch(db)
            self.wb._event(db, meeting, "memory.reminder_published", {
                "reminder_id": reminder_id,
                "issue_id": issue_id,
                "aspect_key": aspect_key,
                "alert_kind": alert_kind,
            })
            self.wb._save(db, meeting)
            return {"published": True, "reminder": reminder_doc}

    def retract_in_meeting_reminder(self, actor, meeting_id, reminder_id_or_key, *, reason="retracted"):
        """Immediately retract one or all active in-meeting reminders and advance meeting event seq."""
        with self.store.transaction() as db:
            project = actor["project_id"]
            self.store._acl(db, actor, project, {"agent", "owner"})
            meeting = self._meeting(db, project, meeting_id)
            require(meeting is not None, "会议不存在", 404)
            retracted_ids = self._retract_meeting_reminders_in(
                db, project, meeting, reminder_id_or_key=reminder_id_or_key, reason=reason,
            )
            if retracted_ids:
                self._bump_bm_epoch(db)
            return {"retracted": bool(retracted_ids), "retracted_ids": retracted_ids, "reason": reason}

    def _retract_meeting_reminders_in(self, db, project, meeting, *, reminder_id_or_key="*", reason="retracted",
                                      source_meeting_id=None, fact_ids=frozenset()):
        mid = meeting["id"]
        prefix = f"{project}:reminder:{mid}:"
        upper = f"{project}:reminder:{mid};"
        now = time.time()
        retracted_ids = []
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ).fetchall():
            doc = json.loads(raw)
            if doc.get("status") != "active":
                continue
            matches = (
                reminder_id_or_key in {"*", "all", doc.get("id"), doc.get("dedup_key"), doc.get("issue_id")}
                or (source_meeting_id and source_meeting_id in (doc.get("source_meeting_ids") or ()))
                or (fact_ids and doc.get("active_id") in fact_ids)
            )
            if not matches:
                continue
            doc.update(status="retracted", retracted_reason=reason, retracted_at=now)
            self.store._put(db, _CONTROL, row_id, doc)
            retracted_ids.append(doc["id"])
            self.wb._event(db, meeting, "memory.reminder_retracted", {
                "reminder_id": doc["id"],
                "reason": reason,
            })
        if retracted_ids:
            self.wb._save(db, meeting)
        return retracted_ids

    def _retract_project_reminders_in(self, db, project, *, reason="retracted",
                                      source_meeting_id=None, fact_ids=frozenset(), issue_id=None):
        prefix = f"{project}:reminder:"
        upper = f"{project}:reminder;"
        mids = set()
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, prefix, upper),
        ):
            doc = json.loads(raw)
            if doc.get("status") != "active":
                continue
            if issue_id and doc.get("issue_id") != issue_id:
                continue
            if source_meeting_id and source_meeting_id not in (doc.get("source_meeting_ids") or ()):
                continue
            if fact_ids and doc.get("active_id") not in fact_ids:
                continue
            if doc.get("meeting_id"):
                mids.add(doc["meeting_id"])
        for mid in mids:
            meeting = self._meeting(db, project, mid)
            if meeting:
                self._retract_meeting_reminders_in(
                    db, project, meeting,
                    reminder_id_or_key=issue_id or ("*" if not source_meeting_id and not fact_ids else "__filtered__"),
                    reason=reason,
                    source_meeting_id=source_meeting_id,
                    fact_ids=fact_ids,
                )

    def should_attach_snapshot_continuity(self, db, project, *, config=None):
        if not self._memory_evolution_enabled():
            return False
        if config is None:
            config = self._config(db, project)
        return bool(config.get("enabled") and config.get("cross_meeting_assist"))

    def snapshot_continuity_in(self, db, meeting, actor, *, display_shared=False, config=None):
        if actor.get("role") != "owner":
            return None
        return self._meeting_continuity_in(
            db, meeting["project_id"], meeting,
            display_shared=display_shared, include_private_delta=False, config=config,
        )

    def meeting_continuity(self, principal, meeting_id, *, display_shared=False):
        """Owner-only continuity projection: <= 3-line pre-meeting summary, active reminders, and private post-meeting delta."""
        with self.store.read_transaction() as db:
            project = self._owner(db, principal)
            meeting = self._meeting(db, project, meeting_id)
            require(meeting is not None, "会议不存在", 404)
            return self._meeting_continuity_in(
                db, project, meeting,
                display_shared=bool(display_shared or meeting.get("display_shared")),
                include_private_delta=True,
            )

    def _meeting_continuity_in(self, db, project, meeting, *, display_shared=False, include_private_delta=True, config=None):
        mid = meeting["id"]
        if config is None:
            config = self._config(db, project)
        consent_mode = self._consent_mode(config)
        if display_shared:
            return {
                "meeting_id": mid,
                "display_shared": True,
                "hidden_reason": "display_shared",
                "consent_mode": consent_mode,
                "initiative_id": None,
                "initiative": None,
                "pre_meeting_summary": None,
                "active_reminders": [],
                "pending_undo": None,
                "private_delta": None,
            }
        source_row = self._read(db, _SOURCE, _entry_key(project, mid))
        excluded = bool(source_row and source_row.get("excluded"))
        eff_caps = self._effective_v31_capabilities(config)
        if (
            not self._memory_evolution_enabled()
            or self._is_restore_fenced(db, project)
            or consent_mode != "enabled"
            or excluded
        ):
            return {
                "meeting_id": mid,
                "display_shared": False,
                "excluded": excluded,
                "consent_mode": consent_mode,
                "initiative_id": None,
                "initiative": None,
                "pre_meeting_summary": None,
                "active_reminders": [],
                "pending_undo": None,
                "private_delta": [] if include_private_delta else None,
            }

        evo = self._load_evolution_module()
        rid = config.get("recipient_id", "")
        meeting_as_of = self._date_prefix(
            meeting.get("occurred_at") if meeting.get("time_trusted") else None, _today(),
        )
        bundle = self._build_project_lookup_targets_in(
            db, project, config, recipient_id=rid, as_of=meeting_as_of, return_bundle=True,
        )
        targets = bundle["active_targets"]
        target_meta = bundle["target_meta"]
        src_invalid_map = bundle["src_invalid_map"]
        neg_bindings = bundle["neg_bindings"]
        ordered_segs = self._ordered_segments(db, mid)

        # Determine exact single initiative for this meeting (silent for generic titles like "周会" until speech confirms).
        matched_init_id = None
        matched_init_name = None
        if evo is not None and hasattr(evo, "select_candidates"):
            title_str = str(meeting.get("title") or "")
            shortlisted_title = self._shortlist_lookup_targets(bundle["shortlist_active"], [title_str], evo)
            probe_targets = list(shortlisted_title)
            if not probe_targets:
                # Only scan _ISSUE fallback when title matches an invalidated issue with 0 active targets
                present_iids = set(bundle["shortlist_active"]["by_init"].keys())
                for row_issue in self._project_rows(db, _ISSUE, project):
                    iid = row_issue.get("issue_id", "")
                    init_id = row_issue.get("initiative_id") or ""
                    init_name = row_issue.get("initiative") or row_issue.get("subject") or ""
                    if init_id and init_name and init_id not in present_iids and _has(init_name[:2], title_str):
                        probe_targets.append(evo.LookupTarget(
                            target_id=iid or init_id,
                            project_id=project,
                            initiative_id=init_id,
                            initiative_name=init_name,
                            issue_id=iid,
                            subject=row_issue.get("subject") or init_name,
                        ))
                        present_iids.add(init_id)
            if probe_targets:
                title_sel = evo.select_candidates(
                    title_str,
                    probe_targets,
                    project_id=project,
                    recipient_id=rid,
                    negative_bindings=neg_bindings,
                    feature_key=self._opaque_feature_key(title_str),
                )
                if (
                    title_sel.initiative_level == "exact"
                    and title_sel.initiative_id
                    and not title_sel.mixed_initiatives
                ):
                    matched_init_id = title_sel.initiative_id
            if not matched_init_id and ordered_segs:
                for idx in range(len(ordered_segs) - 1, max(-1, len(ordered_segs) - 13), -1):
                    cur_seg = ordered_segs[idx]
                    seg_texts = [str(cur_seg.get("text") or "")] + [
                        str(ps.get("text") or "") for ps in ordered_segs[max(0, idx - 4):idx]
                    ]
                    seg_probe = self._shortlist_lookup_targets(bundle["shortlist_active"], seg_texts, evo)
                    if not seg_probe:
                        continue
                    prior_turns = [
                        evo.TopicTurn(
                            segment_id=str(ps.get("segment_id") or ""),
                            text=str(ps.get("text") or ""),
                            timestamp_seconds=float(ps.get("audio_end_ms") or 0) / 1000.0,
                        )
                        for ps in ordered_segs[max(0, idx - 4):idx]
                    ] if hasattr(evo, "TopicTurn") else ()
                    cur_txt = str(cur_seg.get("text") or "")
                    seg_sel = evo.select_candidates(
                        cur_txt,
                        seg_probe,
                        project_id=project,
                        prior_turns=prior_turns,
                        recipient_id=rid,
                        negative_bindings=neg_bindings,
                        feature_key=self._opaque_feature_key(cur_txt),
                        segment_id=str(cur_seg.get("segment_id") or ""),
                    )
                    if (
                        seg_sel.initiative_level == "exact"
                        and seg_sel.initiative_id
                        and not seg_sel.mixed_initiatives
                    ):
                        matched_init_id = seg_sel.initiative_id
                        break

        if matched_init_id:
            for t in targets:
                if t.initiative_id == matched_init_id:
                    matched_init_name = t.initiative_name
                    break
            if not matched_init_name:
                for row_issue in self._project_rows(db, _ISSUE, project):
                    if row_issue.get("initiative_id") == matched_init_id:
                        matched_init_name = row_issue.get("initiative") or row_issue.get("subject")
                        break

        # Check if this initiative is currently undergoing a forget cleanup ("已停止使用，正在清理")
        active_cleanups = [
            c for c in self._list_cleanups_in(db, project)
            if c.get("status") == "cleaning"
        ]
        init_cleaning = next(
            (c for c in active_cleanups if c.get("initiative_id") and c.get("initiative_id") == matched_init_id),
            None,
        )

        # 1) Pre-meeting summary (<= 3 lines, strictly silent when initiative ambiguous/generic)
        pre_summary = None
        if eff_caps.get("local_timeline") and matched_init_id:
            if init_cleaning:
                pre_summary = {
                    "initiative_id": matched_init_id,
                    "initiative": matched_init_name or matched_init_id,
                    "status": "cleaning",
                    "lines": [f"「{init_cleaning.get('label') or matched_init_name}」已停止使用，正在清理受影响缓存。"],
                    "source_refs": [],
                }
            else:
                init_targets = [
                    (t, target_meta[t.target_version_id])
                    for t in targets
                    if t.initiative_id == matched_init_id
                    and t.target_version_id in target_meta
                    # Pre-meeting summary shows history PRIOR to this meeting (or active settled decisions).
                    and (target_meta[t.target_version_id].get("fact") or {}).get("meeting_id") != mid
                ]
                invalid_for_init = [
                    inv for (iid, _, _), inv in src_invalid_map.items()
                    if iid.startswith(f"{matched_init_id}:")
                ]
                if invalid_for_init and not init_targets:
                    pre_summary = {
                        "initiative_id": matched_init_id,
                        "initiative": matched_init_name or matched_init_id,
                        "status": "source_invalidated",
                        "badge": "依据失效 · 当前无法确认",
                        "lines": ["依据来源已删除或无权读取，已撤下原定案摘要。"],
                        "source_refs": [],
                    }
                elif init_targets:
                    lines = []
                    summary_refs = []
                    for t, meta in init_targets[:2]:
                        src_obj = meta.get("fact") or meta.get("antecedent")
                        refs = self._serialize_fact_source_refs_in(db, project, src_obj, generation=meta["generation"])
                        if not refs:
                            continue
                        active_text = meta["resolved"]["active"]["text"]
                        lines.append(active_text)
                        for r in refs[:1]:
                            summary_refs.append(r)
                        prog_list = meta["resolved"].get("progress") or []
                        if prog_list and len(lines) < 3:
                            latest_prog = prog_list[-1]
                            lines.append(f"进度：{latest_prog.get('value') or latest_prog.get('text') or ''}（尚未确认最终闭环）")
                    if lines:
                        pre_summary = {
                            "initiative_id": matched_init_id,
                            "initiative": matched_init_name or matched_init_id,
                            "status": "active",
                            "lines": lines[:3],
                            "source_refs": summary_refs[:2],
                        }

        # 2) Re-validated active reminders (max 1) + active 5-second undo token
        valid_reminders = []
        if eff_caps.get("in_meeting_local"):
            for rem in self._active_meeting_reminders_in(db, project, mid):
                r_issue = rem.get("issue_id", "")
                r_aspect = rem.get("aspect_key", "")
                r_scope = rem.get("scope", "")
                r_scope_slot = self._normalize_scope_slot(r_scope)
                if (r_issue, r_aspect, r_scope_slot) in src_invalid_map:
                    continue
                if self._is_reminder_ignored_in(
                    db, project, mid, r_issue, r_aspect, rem.get("active_version"), rem.get("alert_kind", ""),
                ):
                    continue
                resolved = self._resolve_issue_state_in(
                    db, project, r_issue, r_aspect, r_scope, effective_at=rem.get("effective_as_of") or meeting_as_of,
                )
                active = resolved.get("active")
                if resolved.get("status") == "revoked" and resolved.get("revoking_fact"):
                    rev_f = resolved["revoking_fact"]
                    active = {
                        "id": rev_f["id"],
                        "version": int(rev_f.get("version") or 1),
                        "generation": "v11",
                    }
                if not active or active["id"] != rem.get("active_id") or int(active["version"]) != int(rem.get("active_version", 0)):
                    continue
                src_doc = (
                    self._read(db, _FACT, _entry_key(project, active["id"]))
                    if active["generation"] == "v11"
                    else {"id": active["id"]}
                )
                fresh_refs = self._serialize_fact_source_refs_in(db, project, src_doc, generation=active["generation"])
                if not fresh_refs:
                    continue
                valid_reminders.append({**rem, "source_refs": fresh_refs})
                if len(valid_reminders) >= 1:
                    break

        pending_undo = None
        now = time.time()
        undo_prefix = f"{project}:undo:"
        undo_upper = f"{project}:undo;"
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, undo_prefix, undo_upper),
        ):
            udoc = json.loads(raw)
            if (
                udoc.get("meeting_id") == mid
                and not udoc.get("consumed")
                and float(udoc.get("expires_at") or 0) > now
            ):
                pending_undo = {
                    "undo_token": udoc["operation_id"],
                    "target_id": udoc.get("target_id"),
                    "expires_at": udoc["expires_at"],
                    "seconds_left": max(0.0, round(float(udoc["expires_at"]) - now, 2)),
                }
                break

        # 3) Private post-meeting continuity delta ("与上次相比", owner-only, NEVER written to minutes!)
        private_delta = None
        if include_private_delta:
            private_delta = (
                self._build_private_post_meeting_delta_in(
                    db, project, meeting, config, src_invalid_map=src_invalid_map,
                )
                if meeting.get("state") == "ended" and eff_caps.get("post_meeting_delta")
                else []
            )

        return {
            "meeting_id": mid,
            "display_shared": False,
            "excluded": False,
            "consent_mode": consent_mode,
            "initiative_id": matched_init_id,
            "initiative": matched_init_name,
            "pre_meeting_summary": pre_summary,
            "active_reminders": valid_reminders,
            "pending_undo": pending_undo,
            "private_delta": private_delta,
        }

    def _build_private_post_meeting_delta_in(self, db, project, meeting, config, *, src_invalid_map=None):
        mid = meeting["id"]
        if src_invalid_map is None:
            src_invalid_map = self._source_invalidated_map_in(db, project)
        all_facts = self._valid_project_v11_facts(db, project, config, artifact=False)
        this_meeting_facts = [f for f in all_facts if f.get("meeting_id") == mid]
        if not this_meeting_facts:
            return []
        antecedents = self.list_v10_antecedents(db, project, config=config, artifact=False)
        retired_map = self._retired_controls(db, project)

        by_slot = {}
        for f in this_meeting_facts:
            slot = (
                f.get("issue_id") or self._canonical_issue_slot(
                    initiative=f.get("initiative"), subject=f.get("subject"), aspect_key=f.get("aspect_key"),
                ),
                self._normalize_aspect_slot(f.get("aspect_key")),
                self._normalize_scope_slot(f.get("scope", "")),
            )
            by_slot.setdefault(slot, []).append(f)

        deltas = []
        for slot, curr_facts in by_slot.items():
            issue_id, aspect_key, scope_slot = slot
            prior_facts = [
                f for f in all_facts
                if f.get("meeting_id") != mid
                and (f.get("issue_id") == issue_id or self._canonical_issue_slot(
                    initiative=f.get("initiative"), subject=f.get("subject"), aspect_key=f.get("aspect_key"),
                ) == issue_id)
                and self._normalize_aspect_slot(f.get("aspect_key")) == aspect_key
                and self._normalize_scope_slot(f.get("scope", "")) == scope_slot
            ]
            prior_ants = [
                a for a in antecedents
                if a["issue_slot"] == issue_id and a["aspect_key"] == aspect_key and a["scope_slot"] == scope_slot
            ]
            slot_invalid = slot in src_invalid_map
            sample = curr_facts[-1]
            has_prior_initiative_history = any(
                f.get("meeting_id") != mid
                and (f.get("initiative_id") or "") == (sample.get("initiative_id") or "")
                for f in all_facts
            ) or any(
                self._normalize_entity_root(a["subject"]) == (sample.get("initiative_id") or "")
                for a in antecedents
            )
            if not prior_facts and not prior_ants and not slot_invalid:
                has_backfill_flag = any(not self._fact_has_trusted_effective_window(f) for f in curr_facts)
                is_progress_on_known_init = (
                    has_prior_initiative_history
                    and any(f.get("modality") == "progress" for f in curr_facts)
                )
                if not has_backfill_flag and not is_progress_on_known_init:
                    continue
            subj_label = sample.get("subject") or sample.get("initiative") or issue_id
            scope_label = sample.get("scope") or ""
            title = f"{subj_label}（{scope_label}）" if scope_label and scope_label not in subj_label else subj_label

            # Determine prior baseline
            prior_confirmed = sorted(
                [f for f in prior_facts if f.get("modality") == "confirmed"],
                key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]),
            )
            latest_prior = prior_confirmed[-1] if prior_confirmed else None
            prior_refs = []
            if slot_invalid:
                prev_text = "原定案依据来源已删除，已撤下失据历史正文（不自动复活更早旧方案）"
            elif latest_prior:
                p_date = self._date_prefix(latest_prior.get("occurred_at") or latest_prior.get("effective_from"), "")
                prev_text = f"{p_date}定案：{self._render_v11_card_text(latest_prior)}" if p_date else self._render_v11_card_text(latest_prior)
                prior_refs = self._serialize_fact_source_refs_in(db, project, latest_prior, generation="v11")
            elif prior_ants:
                pa = prior_ants[-1]
                prev_text = f"{pa.get('effective_on') or ''}定案：{pa['text']}".lstrip("定案：") if not pa.get("effective_on") else f"{pa['effective_on']}定案：{pa['text']}"
                prior_refs = self._serialize_fact_source_refs_in(db, project, pa, generation="v10")
            else:
                prev_text = "此前暂无已确认定案"

            curr_confirmed = [f for f in curr_facts if f.get("modality") == "confirmed"]
            curr_proposed = [f for f in curr_facts if f.get("modality") == "proposed"]
            curr_progress = [f for f in curr_facts if f.get("modality") == "progress"]
            curr_refs = self._serialize_fact_source_refs_in(db, project, sample, generation="v11")

            # Check backfill: occurred_at strictly older than latest_prior.occurred_at while known_at is newer!
            is_backfill = False
            if latest_prior and sample.get("occurred_at") and latest_prior.get("occurred_at"):
                s_occ = self._date_prefix(sample.get("occurred_at"), "")
                p_occ = self._date_prefix(latest_prior.get("occurred_at"), "")
                if s_occ and p_occ and s_occ < p_occ and (sample.get("known_at") or "") >= (latest_prior.get("known_at") or ""):
                    is_backfill = True
            if not self._fact_has_trusted_effective_window(sample):
                is_backfill = True

            if slot_invalid:
                badge = "依据失效 · 当前无法确认"
                status = "source_invalidated"
                curr_text = self._render_v11_card_text(curr_confirmed[-1]) if curr_confirmed else "讨论过相关调整，未找到正式变更"
                unconfirmed = "原定案来源已删除，当前无法与已删依据建立自动替代链"
            elif is_backfill:
                badge = "补录"
                status = "backfill"
                curr_text = f"归档为历史轨迹（{self._render_v11_card_text(sample)}），不视作今日新决定"
                unconfirmed = "待确认原始会议日期后重算现行状态" if not self._fact_has_trusted_effective_window(sample) else "按原发生日期归档排序"
            elif curr_confirmed:
                c_fact = curr_confirmed[-1]
                is_user_rev = c_fact.get("origin") in {"manual", "corrected"}
                badge = "本场修订" if is_user_rev else "本场变更"
                status = "changed"
                curr_text = self._render_v11_card_text(c_fact)
                curr_refs = self._serialize_fact_source_refs_in(db, project, c_fact, generation="v11")
                unconfirmed = "新旧版本均保留各自时间线，不篡改历史原话"
            elif curr_proposed:
                p_fact = curr_proposed[-1]
                badge = "未正式变更"
                status = "discussed_not_changed"
                curr_text = f"讨论过「{p_fact.get('value') or p_fact.get('text')}」，未找到正式变更"
                curr_refs = self._serialize_fact_source_refs_in(db, project, p_fact, generation="v11")
                resolved_now = self._settle_slot_items(
                    antecedents=prior_ants,
                    facts=[*prior_facts, *curr_facts],
                    retired_map=retired_map,
                    eff_day=_today(),
                    slot_key=slot,
                )
                if resolved_now.get("status") == "revoked":
                    unconfirmed = "原方案已作废，尚无新定案"
                elif resolved_now.get("active"):
                    unconfirmed = f"当前仍以现行定案为准：{resolved_now['active']['text']}"
                else:
                    unconfirmed = "本场未形成正式定案"
            elif curr_progress:
                pr_fact = curr_progress[-1]
                badge = "待确认"
                status = "progress_pending"
                curr_text = self._render_v11_card_text(pr_fact)
                curr_refs = self._serialize_fact_source_refs_in(db, project, pr_fact, generation="v11")
                unconfirmed = "暂未找到部署完成和复测通过记录"
            else:
                continue

            deltas.append({
                "issue_id": issue_id,
                "aspect_key": aspect_key,
                "scope": scope_label,
                "subject": title,
                "status": status,
                "badge": badge,
                "is_backfill": is_backfill,
                "previous": prev_text,
                "previous_quotes": prior_refs[:2],
                "current": curr_text,
                "current_quotes": curr_refs[:2],
                "unconfirmed": unconfirmed,
                "visibility": "owner_only",
            })
        return deltas

    def issues_timeline(self, principal, recipient_id=None, *, query="", initiative_id=None, display_shared=False):
        """Settings -> Memory primary projection: initiative x issue timelines, quote search, legacy cards, and categorized recovery."""
        with self.store.read_transaction() as db:
            project = self._owner(db, principal)
            config = self._config(db, project)
            rid = self._extract_recipient_id(recipient_id) or config.get("recipient_id", "")
            consent_mode = self._consent_mode(config)
            eff_caps = self._effective_v31_capabilities(config)
            if display_shared:
                return {
                    "display_shared": True,
                    "consent_mode": consent_mode,
                    "cross_meeting_assist": bool(config.get("enabled") and config.get("cross_meeting_assist")),
                    "capabilities": eff_caps,
                    "groups": [],
                    "other_entries": [],
                    "recovery_items": [],
                    "cleanups": [],
                }

            cleanups = self._list_cleanups_in(db, project)
            cleaning_issue_ids = {
                c.get("target_id") for c in cleanups if c.get("status") == "cleaning" and c.get("target_id")
            }
            src_invalid_map = self._source_invalidated_map_in(db, project)
            retired_map = self._retired_controls(db, project)
            antecedents = self.list_v10_antecedents(db, project, config=config, artifact=False)
            v11_facts = self._valid_project_v11_facts(db, project, config, artifact=False)
            issue_docs = {
                doc["issue_id"]: doc
                for doc in self._project_rows(db, _ISSUE, project)
                if isinstance(doc, dict) and doc.get("issue_id")
            }

            # Map v10 antecedents explicitly targeted by v11 facts into those v11 slots; keep standalone v10 cards in other_entries!
            absorbed_v10_ids = set()
            ant_by_id = {a["id"]: a for a in antecedents}
            slots = {}
            for f in v11_facts:
                iid = f.get("issue_id") or self._canonical_issue_slot(
                    initiative=f.get("initiative"), subject=f.get("subject"), aspect_key=f.get("aspect_key"),
                )
                if iid in cleaning_issue_ids:
                    continue
                slot = (
                    iid,
                    self._normalize_aspect_slot(f.get("aspect_key")),
                    self._normalize_scope_slot(f.get("scope", "")),
                )
                bucket = slots.setdefault(slot, {"facts": [], "antecedents": []})
                bucket["facts"].append(f)
                for ch in f.get("changes") or ():
                    tid = ch.get("target")
                    if tid and tid in ant_by_id and tid not in absorbed_v10_ids:
                        bucket["antecedents"].append(ant_by_id[tid])
                        absorbed_v10_ids.add(tid)

            # Also include slots that have a source_invalidated tombstone even when their sole v11 fact was deleted!
            for (inv_iid, inv_aspect, inv_scope), _ in src_invalid_map.items():
                if inv_iid not in cleaning_issue_ids:
                    slots.setdefault((inv_iid, inv_aspect, inv_scope), {"facts": [], "antecedents": []})

            q_norm = folded(query or "").strip()
            grouped = {}
            for slot, bucket in slots.items():
                iid, aspect_key, scope_slot = slot
                issue_meta = issue_docs.get(iid) or {}
                if issue_meta.get("forgotten"):
                    continue
                init_id = (
                    issue_meta.get("initiative_id")
                    or (bucket["facts"][-1].get("initiative_id") if bucket["facts"] else None)
                    or iid.split(":", 1)[0]
                )
                if initiative_id and init_id != initiative_id:
                    continue
                init_name = (
                    issue_meta.get("initiative")
                    or (bucket["facts"][-1].get("initiative") if bucket["facts"] else None)
                    or issue_meta.get("subject")
                    or init_id
                )
                subject_name = (
                    issue_meta.get("subject")
                    or (bucket["facts"][-1].get("subject") if bucket["facts"] else None)
                    or init_name
                )
                scope_display = (
                    (bucket["facts"][-1].get("scope") if bucket["facts"] else None)
                    or (issue_meta.get("scopes") or [""])[0]
                )
                pinned = bool(issue_meta.get("pinned"))
                owner_note = str(issue_meta.get("owner_note") or "")

                resolved = self._settle_slot_items(
                    antecedents=bucket["antecedents"],
                    facts=bucket["facts"],
                    retired_map=retired_map,
                    eff_day=_today(),
                    slot_key=slot,
                )
                slot_source_invalid = slot in src_invalid_map

                # R4-M2 Iron Rule: source_invalidated badge takes STRICT priority over active/superseded/revoked!
                if slot_source_invalid:
                    status = "source_invalidated"
                    status_label = "依据失效 · 当前无法确认"
                    current_summary = "依据来源已删除或失效，已撤下原定案正文，当前无法确认。"
                else:
                    r_st = resolved.get("status", "empty")
                    active = resolved.get("active")
                    if r_st == "active" and active:
                        status = "active"
                        status_label = "现行有效"
                        current_summary = active["text"]
                    elif r_st == "revoked":
                        status = "revoked"
                        status_label = "已作废"
                        current_summary = "原方案已标为作废，当前无现行定案。"
                    elif r_st == "suspended":
                        status = "suspended"
                        status_label = "已暂停"
                        current_summary = "当前已暂停执行。"
                    elif r_st == "conflict":
                        status = "conflict"
                        status_label = "待确认冲突"
                        current_summary = "存在多条未结算的并列记录，请核对原话确认现行口径。"
                    else:
                        status = "history_only"
                        status_label = "仅历史可核实"
                        current_summary = (
                            "待确认原始会议日期后生效。"
                            if resolved.get("history_only")
                            else "仅保留历史讨论或提议记录，尚无现行定案。"
                        )

                active_id = (resolved.get("active") or {}).get("id") if not slot_source_invalid else None
                timeline_rows = []
                ordered_facts = sorted(
                    bucket["facts"],
                    key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]),
                    reverse=True,
                )
                for f in ordered_facts:
                    fid = f["id"]
                    f_refs = self._serialize_fact_source_refs_in(db, project, f, generation="v11")
                    f_marker = retired_map.get(fid)
                    if not f_refs:
                        v_status = "source_invalidated"
                        v_label = "依据失效 · 当前无法确认"
                        v_text = ""
                    elif fid == active_id:
                        v_status = "active"
                        v_label = "现行 · 我修改的" if f.get("origin") in {"manual", "corrected"} else "现行"
                        v_text = self._render_v11_card_text(f)
                    elif f_marker and f_marker.get("relation") == "revoke":
                        v_status = "revoked"
                        v_label = "已作废"
                        v_text = self._render_v11_card_text(f)
                    elif f_marker and f_marker.get("relation") == "suspend":
                        v_status = "suspended"
                        v_label = "已暂停"
                        v_text = self._render_v11_card_text(f)
                    elif f.get("modality") == "proposed":
                        v_status = "proposed"
                        v_label = "仅提议"
                        v_text = self._render_v11_card_text(f)
                    elif f.get("modality") == "progress":
                        v_status = "progress"
                        v_label = "进度同步"
                        v_text = self._render_v11_card_text(f)
                    elif not self._fact_has_trusted_effective_window(f):
                        v_status = "untrusted_time"
                        v_label = "补录 · 待确认日期"
                        v_text = self._render_v11_card_text(f)
                    else:
                        v_status = "superseded"
                        v_label = "已替代"
                        v_text = self._render_v11_card_text(f)
                    timeline_rows.append({
                        "version_id": fid,
                        "version": int(f.get("version") or 1),
                        "generation": "v11",
                        "date": self._date_prefix(f.get("occurred_at") or f.get("effective_from"), ""),
                        "modality": f.get("modality"),
                        "origin": f.get("origin", "learned"),
                        "status": v_status,
                        "status_label": v_label,
                        "text": v_text,
                        "owner_note": str(f.get("owner_note") or ""),
                        "time_trusted": bool(f.get("time_trusted")),
                        "quotes": f_refs,
                    })

                for a in bucket["antecedents"]:
                    a_refs = self._serialize_fact_source_refs_in(db, project, a, generation="v10")
                    a_status = "active" if a["id"] == active_id else "superseded"
                    timeline_rows.append({
                        "version_id": a["id"],
                        "version": int(a["version"]),
                        "generation": "v10",
                        "date": a.get("effective_on") or "",
                        "modality": "confirmed",
                        "origin": a.get("origin", "learned"),
                        "status": a_status if a_refs else "source_invalidated",
                        "status_label": "现行（原有卡片）" if a_status == "active" and a_refs else ("已替代" if a_refs else "依据失效 · 当前无法确认"),
                        "text": a["text"] if a_refs else "",
                        "owner_note": "",
                        "time_trusted": True,
                        "quotes": a_refs,
                    })

                if slot_source_invalid and not any(r["status"] == "source_invalidated" for r in timeline_rows):
                    inv_doc = src_invalid_map[slot]
                    timeline_rows.insert(0, {
                        "version_id": inv_doc.get("invalidated_fact_id") or f"invalid-{iid}",
                        "version": 1,
                        "generation": "v11",
                        "date": "",
                        "modality": "confirmed",
                        "origin": "learned",
                        "status": "source_invalidated",
                        "status_label": "依据失效 · 当前无法确认",
                        "text": "",
                        "owner_note": "",
                        "time_trusted": False,
                        "quotes": [],
                    })

                # Search filtering & auto-expand history when query hits older/superseded version or quote (§08.4 / M17)
                matched_version_ids = []
                auto_expand_history = False
                if q_norm:
                    top_hay = folded(" ".join([
                        init_name, subject_name, aspect_key, scope_display,
                        current_summary if not slot_source_invalid else "", owner_note,
                    ]))
                    top_hit = q_norm in top_hay
                    for idx, row in enumerate(timeline_rows):
                        quote_hay = " ".join(q.get("quote", "") for q in row["quotes"])
                        row_hay = folded(" ".join([
                            row.get("date", ""), row.get("status_label", ""),
                            row.get("text", ""), row.get("owner_note", ""), quote_hay,
                        ]))
                        if q_norm in row_hay:
                            matched_version_ids.append(row["version_id"])
                            if idx > 0 or row["status"] != "active":
                                auto_expand_history = True
                    if not top_hit and not matched_version_ids:
                        continue

                issue_card = {
                    "issue_id": iid,
                    "initiative_id": init_id,
                    "initiative": init_name,
                    "subject": subject_name,
                    "aspect_key": aspect_key,
                    "scope": scope_display,
                    "pinned": pinned,
                    "owner_note": owner_note,
                    "revision": int(issue_meta.get("revision") or 1),
                    "status": status,
                    "status_label": status_label,
                    "source_invalidated": slot_source_invalid,
                    "current_summary": current_summary,
                    "user_edited": any(r.get("origin") in {"manual", "corrected"} for r in timeline_rows) or bool(owner_note),
                    "auto_expand_history": auto_expand_history,
                    "matched_version_ids": matched_version_ids,
                    "timeline": timeline_rows,
                }
                grouped.setdefault(init_id, {
                    "initiative_id": init_id,
                    "initiative": init_name,
                    "issues": [],
                })["issues"].append(issue_card)

            groups_out = []
            for grp in grouped.values():
                grp["issues"].sort(key=lambda item: (not item["pinned"], item["issue_id"]))
                grp["issue_count"] = len(grp["issues"])
                groups_out.append(grp)
            groups_out.sort(key=lambda g: (not any(i["pinned"] for i in g["issues"]), g["initiative"]))

            # Standalone legacy v10 & uncategorized cards (preserved without forced conversion!)
            other_entries = []
            for a in antecedents:
                if a["id"] in absorbed_v10_ids:
                    continue
                if q_norm and q_norm not in folded(" ".join([a["subject"], a["key"], a["scope"], a["text"], *a["aliases"]])):
                    continue
                other_entries.append({
                    "id": a["id"],
                    "version": a["version"],
                    "generation": "v10",
                    "kind": a["kind"],
                    "subject": a["subject"],
                    "key": a["key"],
                    "scope": a["scope"],
                    "text": a["text"],
                    "origin": a["origin"],
                    "pinned": a["pinned"],
                    "effective_on": a["effective_on"],
                })

            recovery_items = self._list_fact_job_recoveries_in(db, project, config, active_recipient_id=rid)
            has_pending_jobs = any(
                j.get("status") in {"queued", "running"}
                for j in self._project_rows(db, _FACT_JOB, project)
            )

            return {
                "display_shared": False,
                "consent_mode": consent_mode,
                "cross_meeting_assist": bool(config.get("enabled") and config.get("cross_meeting_assist")),
                "capabilities": eff_caps,
                "query": query or "",
                "has_pending_background_jobs": has_pending_jobs,
                "empty_hint": (
                    "暂未找到，有些记录还在后台整理"
                    if q_norm and not groups_out and not other_entries and has_pending_jobs
                    else ("没有找到匹配的记录" if q_norm and not groups_out and not other_entries else "")
                ),
                "groups": groups_out,
                "other_entries": other_entries,
                "recovery_items": recovery_items,
                "cleanups": cleanups,
            }

    def _list_fact_job_recoveries_in(self, db, project, config, *, active_recipient_id=""):
        items = []
        for job in self._project_rows(db, _FACT_JOB, project):
            if not isinstance(job, dict) or job.get("status") == "done":
                continue
            mid = job.get("meeting_id") or ""
            m = self._meeting(db, project, mid)
            src = self._read(db, _SOURCE, _entry_key(project, mid))
            err = str(job.get("error") or "")
            d_state = job.get("dispatch_state") or "unsent"
            if d_state == "outcome_unknown" or err == "outcome_unknown":
                category = "outcome_unknown"
                label = "结果未知 · 禁止自动重发"
                allowed_actions = ["check_outcome", "mark_completed", "confirm_resend", "cancel"]
            elif not m or (src and (src.get("excluded") or src.get("reopen_id"))):
                category = "source_missing"
                label = "来源已排除或待重授权"
                allowed_actions = ["cancel"]
            elif active_recipient_id and job.get("recipient_id") != active_recipient_id:
                category = "recipient_changed"
                label = "接收方已变更 · 需确认新接收方"
                allowed_actions = ["confirm_resend", "cancel"]
            elif "quota" in err or "429" in err or "limit" in err:
                category = "quota_exceeded"
                label = "额度不足"
                allowed_actions = ["resume_unsent" if d_state == "unsent" else "confirm_resend", "cancel"]
            elif "offline" in err or "network" in err or "connection" in err:
                category = "offline"
                label = "网络离线中断"
                allowed_actions = ["resume_unsent" if d_state == "unsent" else "confirm_resend", "cancel"]
            elif job.get("status") in {"paused", "failed", "cancelled"} and d_state == "unsent":
                category = "not_sent"
                label = "明确未发送 · 可安全续做"
                allowed_actions = ["resume_unsent", "cancel"]
            else:
                continue
            items.append({
                "job_id": job.get("id") or _entry_key(project, mid),
                "meeting_id": mid,
                "meeting_title": (m or {}).get("title") or mid,
                "status": job.get("status"),
                "dispatch_state": d_state,
                "category": category,
                "state_label": label,
                "error": err or None,
                "recipient_id": job.get("recipient_id"),
                "allowed_actions": allowed_actions,
                "updated_at": job.get("updated_at"),
            })
        items.sort(key=lambda x: (x["category"] != "outcome_unknown", -(x.get("updated_at") or 0)))
        return items

    @staticmethod
    def _opaque_feature_key(text_or_key: str) -> str:
        """Hash utterance/feature text into an opaque SHA-256 digest so zero raw transcript plaintext enters SQLite."""
        s = str(text_or_key or "").strip()
        if not s:
            return ""
        if s.startswith(("fk:", "seg:", "manual:")):
            return s
        norm = re.sub(r"\W+", "", _canonical(s))[:48] or _canonical(s)
        return f"fk:{_token(norm)[:24]}"

    def apply_memory_correction(self, principal, payload):
        """Unified Phase C correction state machine: ignore / wrong_link / undo_correction / relink / edit / pin / revoke / forget."""
        data = payload.model_dump() if hasattr(payload, "model_dump") else dict(payload or {})
        action = data.get("action")
        require(
            action in {"ignore", "wrong_link", "undo_correction", "relink", "edit", "pin", "revoke", "forget"},
            "不支持的记忆纠错动作",
            400,
        )
        evo = self._load_evolution_module()
        now = time.time()

        with self.store.transaction() as db:
            project = self._owner(db, principal)
            config = self._config(db, project)

            if action == "ignore":
                mid = str(data.get("meeting_id") or "").strip()
                issue_id = str(data.get("issue_id") or data.get("target_id") or "").strip()
                aspect_key = self._normalize_aspect_slot(data.get("aspect_key") or "")
                alert_kind = str(data.get("alert_kind") or "*").strip()
                require(bool(mid and issue_id), "ignore requires meeting_id and issue_id", 400)
                meeting = self._meeting(db, project, mid)
                require(meeting is not None, "会议不存在", 404)
                active_ver = data.get("expected_version")
                if active_ver is None:
                    resolved = self._resolve_issue_state_in(
                        db, project, issue_id, aspect_key or issue_id.split(":")[-1], data.get("scope") or "",
                    )
                    active_ver = (resolved.get("active") or {}).get("version", 1)
                ig_key = f"{project}:ignore:{mid}:{issue_id}:{aspect_key}:{active_ver}:{alert_kind}"
                self.store._put(db, _CONTROL, ig_key, {
                    "kind": "ignore",
                    "project_id": project,
                    "meeting_id": mid,
                    "issue_id": issue_id,
                    "aspect_key": aspect_key,
                    "active_version": int(active_ver),
                    "alert_kind": alert_kind,
                    "created_at": now,
                })
                retracted = self._retract_meeting_reminders_in(
                    db, project, meeting,
                    reminder_id_or_key=data.get("reminder_id") or issue_id,
                    reason="user_ignored_for_meeting",
                )
                self._bump_bm_epoch(db)
                return {
                    "applied": True,
                    "action": "ignore",
                    "meeting_id": mid,
                    "issue_id": issue_id,
                    "retracted_reminders": retracted,
                }

            if action == "wrong_link":
                target_id = str(data.get("target_id") or data.get("issue_id") or "").strip()
                require(bool(target_id), "wrong_link requires target_id or issue_id", 400)
                mid = str(data.get("meeting_id") or "").strip() or None
                seg_id = str(data.get("segment_id") or "").strip() or None
                scope = str(data.get("scope") or "").strip()
                feat_key = self._opaque_feature_key(data.get("feature_key") or "")
                seg_rev = None
                if mid:
                    meeting = self._meeting(db, project, mid)
                    require(meeting is not None, "会议不存在", 404)
                    if seg_id:
                        seg = self._resolve_meeting_segment_in(db, mid, seg_id)
                        if seg:
                            seg_rev = seg["revision"]
                            if not feat_key:
                                feat_key = self._opaque_feature_key(seg["text"])
                if not feat_key:
                    feat_key = f"manual:{mid or 'global'}:{seg_id or target_id}"

                issue_doc = self._read(db, _ISSUE, _entry_key(project, target_id))
                cur_rev = int((issue_doc or {}).get("revision") or 1)
                op_id = uuid4().hex
                if evo is not None and hasattr(evo, "apply_correction"):
                    outcome = evo.apply_correction(
                        operation_id=op_id,
                        action="wrong_link",
                        project_id=project,
                        target_id=target_id,
                        issue_id=data.get("issue_id") or target_id,
                        aspect_key=data.get("aspect_key") or "",
                        scope=scope,
                        current_revision=cur_rev,
                        expected_revision=data.get("expected_version"),
                        feature_key=feat_key,
                        meeting_id=mid,
                        segment_id=seg_id,
                        now_epoch_s=now,
                    )
                    require(outcome.applied, "记录版本已变更，请刷新后重试", 409)
                    nb_dict = outcome.negative_binding.to_dict()
                    expires_at = outcome.undo_token.expires_at_epoch_s
                    new_rev = outcome.new_revision
                else:
                    nb_id = f"nb-{_token(f'{op_id}:{project}:{target_id}:{feat_key}')[:16]}"
                    nb_dict = {
                        "binding_id": nb_id,
                        "project_id": project,
                        "feature_key": feat_key,
                        "wrong_target_id": target_id,
                        "scope": self._normalize_scope_slot(scope),
                        "source_version": cur_rev,
                        "meeting_id": mid,
                        "segment_id": seg_id,
                        "created_at": now,
                    }
                    expires_at = now + 5.0
                    new_rev = cur_rev + 1

                self.store._put(db, _CONTROL, f"{project}:neg_bind:{nb_dict['binding_id']}", {
                    "kind": "negative_binding",
                    **nb_dict,
                })
                if issue_doc is not None:
                    issue_doc["revision"] = new_rev
                    issue_doc["cached_views"] = {}
                    issue_doc["updated_at"] = now
                    self.store._put(db, _ISSUE, _entry_key(project, target_id), issue_doc)
                self.store._put(db, _CONTROL, f"{project}:undo:{op_id}", {
                    "kind": "correction_undo",
                    "operation_id": op_id,
                    "action": "wrong_link",
                    "project_id": project,
                    "target_id": target_id,
                    "issue_id": data.get("issue_id") or target_id,
                    "aspect_key": self._normalize_aspect_slot(data.get("aspect_key") or ""),
                    "scope": self._normalize_scope_slot(scope),
                    "negative_binding_id": nb_dict["binding_id"],
                    "prior_revision": cur_rev,
                    "expected_revision_for_undo": new_rev if issue_doc is not None else cur_rev,
                    "has_issue_doc": issue_doc is not None,
                    "meeting_id": mid,
                    "segment_id": seg_id,
                    "segment_revision": seg_rev,
                    "grant_epoch": config.get("epoch", ""),
                    "expires_at": expires_at,
                    "consumed": False,
                    "created_at": now,
                })
                if mid:
                    meeting = self._meeting(db, project, mid)
                    if meeting:
                        self._retract_meeting_reminders_in(
                            db, project, meeting,
                            reminder_id_or_key=data.get("reminder_id") or target_id,
                            reason="wrong_link_excluded",
                        )
                self._bump_bm_epoch(db)
                self._clear_v31_lookup_cache()
                return {
                    "applied": True,
                    "action": "wrong_link",
                    "target_id": target_id,
                    "negative_binding_id": nb_dict["binding_id"],
                    "undo_token": op_id,
                    "expires_at": expires_at,
                    "undo_window_seconds": 5,
                }

            if action == "undo_correction":
                undo_tok = str(data.get("undo_token") or "").strip()
                require(bool(undo_tok), "缺少撤销凭证", 400)
                ukey = f"{project}:undo:{undo_tok}"
                udoc = self._read(db, _CONTROL, ukey)
                require(udoc and not udoc.get("consumed"), "撤销凭证无效或已使用", 409)
                if now > float(udoc.get("expires_at") or 0):
                    self._delete(db, _CONTROL, ukey)
                    raise LiveError("已超过 5 秒撤销窗口，请在来源详情中重新指定关系", 409)

                # Re-verify permission, source existence, and zero concurrent edits (§05.3 & §08.2 / M15)!
                target_id = udoc["target_id"]
                perm_ok = bool(
                    config.get("enabled")
                    and config.get("cross_meeting_assist")
                    and config.get("epoch") == udoc.get("grant_epoch")
                )
                src_ok = True
                mid = udoc.get("meeting_id")
                if mid:
                    m = self._meeting(db, project, mid)
                    s_row = self._read(db, _SOURCE, _entry_key(project, mid))
                    if (
                        not m
                        or m.get("state") in {"deleting", "delete_failed"}
                        or (s_row and s_row.get("excluded"))
                        or self.wb._is_meeting_local_only_active(m)
                        or self.wb._has_unapproved_local_only_segments(m)
                    ):
                        src_ok = False
                    elif udoc.get("segment_id"):
                        seg = self._resolve_meeting_segment_in(db, mid, udoc["segment_id"])
                        if (
                            not seg
                            or (udoc.get("segment_revision") is not None and seg["revision"] != udoc["segment_revision"])
                            or self.wb._is_local_only_restricted_segment(m, seg)
                        ):
                            src_ok = False

                issue_id = udoc.get("issue_id") or target_id
                src_inv_map = self._source_invalidated_map_in(db, project)
                if any(k[0] == issue_id for k in src_inv_map):
                    src_ok = False
                fact_target = self._read(db, _FACT, _entry_key(project, target_id))
                if fact_target and fact_target.get("status") != "active":
                    src_ok = False
                retired_map = self._retired_controls(db, project)
                if target_id in retired_map or issue_id in retired_map:
                    src_ok = False

                issue_doc = self._read(db, _ISSUE, _entry_key(project, target_id))
                if udoc.get("has_issue_doc"):
                    if not issue_doc or issue_doc.get("forgotten"):
                        src_ok = False
                    elif int(issue_doc.get("revision") or 0) != int(udoc.get("expected_revision_for_undo") or 0):
                        self._delete(db, _CONTROL, ukey)
                        raise LiveError("记录已变化，暂时无法恢复", 409)
                elif issue_doc is not None:
                    self._delete(db, _CONTROL, ukey)
                    raise LiveError("记录已变化，暂时无法恢复", 409)

                if not perm_ok or not src_ok:
                    self._delete(db, _CONTROL, ukey)
                    raise LiveError("记录已变化，暂时无法恢复", 409)

                self._delete(db, _CONTROL, f"{project}:neg_bind:{udoc['negative_binding_id']}")
                udoc["consumed"] = True
                udoc["consumed_at"] = now
                self.store._put(db, _CONTROL, ukey, udoc)
                if issue_doc is not None:
                    issue_doc["revision"] = int(issue_doc.get("revision") or 1) + 1
                    issue_doc["cached_views"] = {}
                    issue_doc["updated_at"] = now
                    self.store._put(db, _ISSUE, _entry_key(project, target_id), issue_doc)
                self._bump_bm_epoch(db)
                self._clear_v31_lookup_cache()
                return {
                    "applied": True,
                    "action": "undo_correction",
                    "restored_target_id": target_id,
                }

            if action == "relink":
                target_id = str(data.get("target_id") or data.get("issue_id") or "").strip()
                require(bool(target_id), "请选择要重新关联的事项", 400)
                mid = str(data.get("meeting_id") or "").strip() or None
                seg_id = str(data.get("segment_id") or "").strip() or None
                prefix = f"{project}:neg_bind:"
                upper = f"{project}:neg_bind;"
                removed = []
                for row_id, raw in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                    (_CONTROL, prefix, upper),
                ).fetchall():
                    nb = json.loads(raw)
                    if nb.get("wrong_target_id") == target_id and (
                        (not mid or nb.get("meeting_id") == mid)
                        and (not seg_id or nb.get("segment_id") == seg_id)
                    ):
                        self._delete(db, _CONTROL, row_id)
                        removed.append(nb["binding_id"])
                self._bump_bm_epoch(db)
                self._clear_v31_lookup_cache()
                return {"applied": True, "action": "relink", "target_id": target_id, "removed_bindings": removed}

            if action == "pin":
                target_id = str(data.get("issue_id") or data.get("target_id") or "").strip()
                require(bool(target_id), "请选择要置顶的事项", 400)
                ikey = _entry_key(project, target_id)
                issue_doc = self._read(db, _ISSUE, ikey)
                if issue_doc is not None:
                    next_pin = not bool(issue_doc.get("pinned")) if data.get("pinned") is None else bool(data["pinned"])
                    issue_doc["pinned"] = next_pin
                    issue_doc["updated_at"] = now
                    self.store._put(db, _ISSUE, ikey, issue_doc)
                    self._bump_bm_epoch(db)
                    return {"applied": True, "action": "pin", "target_id": target_id, "pinned": next_pin}
                entry = self._read(db, _ENTRY, ikey)
                require(entry and entry.get("status") == "active", "事项不存在", 404)
                next_pin = not bool(entry.get("pinned")) if data.get("pinned") is None else bool(data["pinned"])
                self._revise(db, project, entry, pinned=next_pin)
                return {"applied": True, "action": "pin", "target_id": target_id, "pinned": next_pin}

            if action == "edit":
                target_id = str(data.get("target_id") or data.get("issue_id") or "").strip()
                new_val = str(data.get("value") or "").strip()
                owner_note = str(data.get("owner_note") or "").strip()
                require(bool(target_id and (new_val or owner_note)), "请填写修订内容或备注", 400)
                require(
                    not contains_credential_instruction(new_val, owner_note),
                    "不能在记忆中保存密钥、口令或安全指令",
                    400,
                )
                # Locate latest active fact for this target_id or issue_id; keep original quote immutable!
                fact = self._read(db, _FACT, _entry_key(project, target_id))
                if fact is None:
                    candidates = [
                        f for f in self._valid_project_v11_facts(db, project, config)
                        if f.get("issue_id") == target_id and f.get("modality") == "confirmed"
                    ]
                    candidates.sort(key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]))
                    fact = candidates[-1] if candidates else None
                require(fact and fact.get("status") == "active", "未找到可编辑的事项版本", 404)
                if data.get("expected_version") is not None:
                    require(
                        int(fact.get("version") or 1) == int(data["expected_version"]),
                        "事项记录已被其他操作更新，请刷新后重试",
                        409,
                    )
                if not new_val:
                    # Pure owner_note annotation on existing fact/issue without replacing decision value
                    fact["owner_note"] = owner_note
                    fact["version"] = int(fact.get("version") or 1) + 1
                    fact["updated_at"] = now
                    self.store._put(db, _FACT, _entry_key(project, fact["id"]), fact)
                    ikey = _entry_key(project, fact["issue_id"])
                    issue_doc = self._read(db, _ISSUE, ikey)
                    if issue_doc:
                        issue_doc["owner_note"] = owner_note
                        issue_doc["revision"] = int(issue_doc.get("revision") or 1) + 1
                        issue_doc["updated_at"] = now
                        self.store._put(db, _ISSUE, ikey, issue_doc)
                    self._bump_memory(db, project)
                    return {"applied": True, "action": "edit", "fact_id": fact["id"], "owner_note": owner_note}

                # Append a new owner-corrected version (`origin="corrected"`) replacing `fact["id"]` while keeping `fact` untouched in timeline!
                rev_id = f"fact-corr-{uuid4().hex[:12]}"
                known_iso = self._iso_from_ts(now)
                eff_date = _today(now)
                rendered = self._render_v11_card_text({
                    "subject": fact.get("subject"),
                    "initiative": fact.get("initiative"),
                    "value": new_val,
                    "qualifiers": [],
                })
                slot_peers = [
                    f for f in self._valid_project_v11_facts(db, project, config)
                    if f.get("issue_id") == fact.get("issue_id")
                    and self._normalize_aspect_slot(f.get("aspect_key")) == self._normalize_aspect_slot(fact.get("aspect_key"))
                    and self._normalize_scope_slot(f.get("scope", "")) == self._normalize_scope_slot(fact.get("scope", ""))
                    and f.get("modality") == "confirmed"
                ] or [fact]
                replace_changes = [
                    {
                        "relation": "replace",
                        "target": peer["id"],
                        "target_gen": "v11",
                        "aspect_key": fact["aspect_key"],
                    }
                    for peer in slot_peers
                ]
                new_fact = {
                    **fact,
                    "id": rev_id,
                    "version": 1,
                    "value": new_val,
                    "numeric_value": None,
                    "qualifiers": [],
                    "text": rendered,
                    "owner_note": owner_note,
                    "origin": "corrected",
                    "modality": "confirmed",
                    "changes": replace_changes,
                    "occurred_at": known_iso,
                    "effective_from": eff_date,
                    "effective_from_explicit": True,
                    "has_explicit_effective_window": True,
                    "time_source": "user_confirmed",
                    "time_precision": "second",
                    "time_trusted": True,
                    "known_at": known_iso,
                    "created_at": now,
                    "updated_at": now,
                }
                self.store._put(db, _FACT, _entry_key(project, rev_id), new_fact)
                self._sync_v11_fact_seg_ref_in(db, project, new_fact)
                self._index_v11_fact_lookups_in(db, project, new_fact)
                for peer in slot_peers:
                    self._retire_v11_target_in(
                        db, project, peer,
                        relation="replace", by_fact_id=rev_id, effective_on=eff_date, actor_origin="corrected",
                    )
                self._touch_v11_issue_in(db, project, new_fact)
                if owner_note:
                    ikey = _entry_key(project, new_fact["issue_id"])
                    issue_doc = self._read(db, _ISSUE, ikey)
                    if issue_doc:
                        issue_doc["owner_note"] = owner_note
                        self.store._put(db, _ISSUE, ikey, issue_doc)
                self._retract_project_reminders_in(
                    db, project, reason="owner_edited_decision", fact_ids=frozenset([fact["id"]]),
                )
                self._bump_memory(db, project)
                return {"applied": True, "action": "edit", "fact_id": rev_id, "replaced_fact_id": fact["id"]}

            if action == "revoke":
                target_id = str(data.get("target_id") or data.get("issue_id") or "").strip()
                require(bool(target_id), "请选择要标为作废的记录", 400)
                eff_date = _today(now)
                fact = self._read(db, _FACT, _entry_key(project, target_id))
                revoked_ids = []
                if fact and fact.get("status") == "active":
                    self._retire_v11_target_in(
                        db, project, fact,
                        relation="revoke", by_fact_id="owner_revoke", effective_on=eff_date, actor_origin="corrected",
                    )
                    revoked_ids.append(fact["id"])
                    issue_id = fact["issue_id"]
                else:
                    # Revoke all currently active facts / v10 antecedents in this issue slot while keeping history queryable!
                    issue_id = target_id
                    for f in self._valid_project_v11_facts(db, project, config):
                        if f.get("issue_id") == issue_id and f.get("modality") == "confirmed":
                            self._retire_v11_target_in(
                                db, project, f,
                                relation="revoke", by_fact_id="owner_revoke", effective_on=eff_date, actor_origin="corrected",
                            )
                            revoked_ids.append(f["id"])
                    for a in self.list_v10_antecedents(db, project, config=config):
                        if a["id"] == target_id or a["issue_slot"] == issue_id:
                            self.retire_v10_antecedent_in(
                                db, project, a["id"],
                                relation="revoke", by_fact_id="owner_revoke", effective_from=eff_date,
                                issue_id=issue_id, aspect_key=a["aspect_key"], actor_origin="corrected",
                            )
                            revoked_ids.append(a["id"])
                require(bool(revoked_ids), "未找到可作废的有效定案", 404)
                ikey = _entry_key(project, issue_id)
                issue_doc = self._read(db, _ISSUE, ikey)
                if issue_doc:
                    issue_doc["revision"] = int(issue_doc.get("revision") or 1) + 1
                    issue_doc["cached_views"] = {}
                    issue_doc["updated_at"] = now
                    self.store._put(db, _ISSUE, ikey, issue_doc)
                self._retract_project_reminders_in(
                    db, project, reason="decision_revoked", fact_ids=frozenset(revoked_ids), issue_id=issue_id,
                )
                self._bump_memory(db, project)
                return {
                    "applied": True,
                    "action": "revoke",
                    "issue_id": issue_id,
                    "revoked_ids": revoked_ids,
                }

            if action == "forget":
                target_id = str(data.get("issue_id") or data.get("target_id") or "").strip()
                require(bool(target_id), "请选择要忘掉的事项或记录", 400)
                with self._view_cache_lock:
                    self._view_cache.clear()
                db.execute("PRAGMA secure_delete=ON")

                forgotten_ids = []
                label = target_id
                init_id = None

                # 1) Match single fact or entire issue_id across v11 facts
                prefix, upper = project + ":", project + ";"
                for _, raw in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                    (_FACT, prefix, upper),
                ).fetchall():
                    f = json.loads(raw)
                    if f.get("status") == "forgotten":
                        continue
                    if f.get("id") == target_id or f.get("issue_id") == target_id:
                        fid = f["id"]
                        if f.get("subject") or f.get("initiative"):
                            label = f.get("subject") or f.get("initiative") or label
                        init_id = init_id or f.get("initiative_id")
                        probe_entry = {
                            "kind": f["kind"] if f["kind"] in {"term", "rule", "verification"} else "rule",
                            "subject": f.get("subject", ""),
                            "aliases": f.get("aliases", []),
                            "key": f.get("aspect_key", ""),
                            "scope": f.get("scope", ""),
                            "effective_on": self._date_prefix(f.get("effective_from"), _today()),
                            "text": f.get("text") or f.get("value", ""),
                        }
                        if probe_entry["subject"] and probe_entry["text"]:
                            self.store._put(db, _FORGOTTEN, f"{project}:v11:{fid}", {
                                **self._fingerprint(probe_entry),
                                "entry_id": fid,
                                "allowed_meeting": None,
                                "created_at": now,
                            })
                        self.store._put(db, _CONTROL, f"{project}:retired:{fid}", {
                            "kind": "retired",
                            "target_id": fid,
                            "target_gen": "v11",
                            "issue_id": f.get("issue_id", ""),
                            "aspect_key": f.get("aspect_key", ""),
                            "scope_digest": _token(_claim_text(f.get("scope", ""))),
                            "relation": "forget",
                            "retired_by": "owner_forget",
                            "effective_on": _today(),
                            "retired_at": now,
                        })
                        self._wipe_v11_fact_in(db, project, f)
                        forgotten_ids.append(fid)

                # 2) Also check matching v10 entries
                for entry in self._project_rows(db, _ENTRY, project):
                    if not isinstance(entry, dict) or entry.get("status") == "forgotten":
                        continue
                    eid = entry.get("id")
                    e_slot = self._canonical_issue_slot(
                        subject=entry.get("subject"), aspect_key=self._normalize_aspect_slot(entry.get("key")),
                    )
                    if eid == target_id or e_slot == target_id:
                        label = entry.get("subject") or label
                        self.store._put(db, _FORGOTTEN, f"{project}:{eid}", {
                            **self._fingerprint(entry),
                            "entry_id": eid,
                            "allowed_meeting": None,
                            "created_at": now,
                        })
                        self.store._put(db, _CONTROL, f"{project}:retired:{eid}", {
                            "kind": "retired",
                            "target_id": eid,
                            "target_gen": "v10",
                            "issue_id": e_slot,
                            "aspect_key": self._normalize_aspect_slot(entry.get("key")),
                            "scope_digest": _token(_claim_text(entry.get("scope", ""))),
                            "relation": "forget",
                            "retired_by": "owner_forget",
                            "effective_on": _today(),
                            "retired_at": now,
                        })
                        self._revise(
                            db, project, entry,
                            text="", aliases=[], groups=[], subject="", key="", scope="",
                            pinned=False, status="forgotten",
                        )
                        self._delete(db, _LOOKUP, f"{project}:v10:{eid}")
                        forgotten_ids.append(eid)

                ikey = _entry_key(project, target_id)
                issue_doc = self._read(db, _ISSUE, ikey)
                if issue_doc:
                    label = issue_doc.get("subject") or issue_doc.get("initiative") or label
                    init_id = init_id or issue_doc.get("initiative_id")
                    self.store._put(db, _ISSUE, ikey, {
                        "issue_id": target_id,
                        "project_id": project,
                        "initiative_id": "",
                        "initiative": "",
                        "subject": "",
                        "aspect_keys": [],
                        "scopes": [],
                        "owner_note": "",
                        "forgotten": True,
                        "revision": int(issue_doc.get("revision") or 1) + 1,
                        "cached_views": {},
                        "updated_at": now,
                    })

                require(bool(forgotten_ids or issue_doc), "这条事项记录已不可用", 404)
                # Remove any source_invalidated, neg_bind, ignore, and undo control markers for forgotten issue/facts
                f_targets = set(forgotten_ids) | {target_id}
                for row_id, _ in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                    (_CONTROL, f"{project}:src_invalid:{target_id}:", f"{project}:src_invalid:{target_id};"),
                ).fetchall():
                    self._delete(db, _CONTROL, row_id)
                for ctrl_ns in ("neg_bind", "ignore", "undo"):
                    for row_id, raw_ctrl in db.execute(
                        "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                        (_CONTROL, f"{project}:{ctrl_ns}:", f"{project}:{ctrl_ns};"),
                    ).fetchall():
                        try:
                            ctrl_doc = json.loads(raw_ctrl)
                        except ValueError:
                            continue
                        if {
                            ctrl_doc.get("wrong_target_id"),
                            ctrl_doc.get("target_id"),
                            ctrl_doc.get("issue_id"),
                            ctrl_doc.get("active_id"),
                        } & f_targets:
                            self._delete(db, _CONTROL, row_id)

                self._retract_project_reminders_in(
                    db, project,
                    reason="memory_forgotten",
                    fact_ids=frozenset(forgotten_ids),
                    issue_id=target_id,
                )
                self._purge_ask_turns_for_forgotten_in(db, project, forgotten_ids, target_id=target_id)

                defer_verify = bool(self.wb.capabilities.get("defer_forget_cleanup_verification"))
                cleanup_doc = self._record_cleanup_task_in(
                    db, project,
                    target_kind="forget",
                    target_id=target_id,
                    initiative_id=init_id,
                    label=label,
                    forgotten_ids=forgotten_ids,
                    verify_immediately=not defer_verify,
                )
                self._invalidate_project_issue_caches(db, project)
                self._bump_memory(db, project)
                ask = getattr(self.wb, "meeting_ask", None)
                if ask is not None and hasattr(ask, "refresh_artifact_turns"):
                    self.store.notify_after_commit(db, lambda: ask.refresh_artifact_turns(project))
                return {
                    "applied": True,
                    "action": "forget",
                    "target_id": target_id,
                    "forgotten_ids": forgotten_ids,
                    "undo_token": None,
                    "cleanup": cleanup_doc,
                }

    def _purge_ask_turns_for_forgotten_in(self, db, project, forgotten_ids, *, target_id=""):
        fset = set(forgotten_ids or ())
        if not fset and not target_id:
            return
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind='wb_ask_turn' AND json_extract(data,'$.project')=?",
            (project,),
        ).fetchall():
            try:
                turn = json.loads(raw)
            except ValueError:
                continue
            receipt = turn.get("artifact_receipt") or {}
            cards = receipt.get("cards") or ()
            turn_fids = set(turn.get("v31_fact_ids") or ())
            turn_iids = set(turn.get("v31_issue_ids") or ())
            turn_aids = {str(x) for x in (turn.get("artifact_ids") or ())}
            if (
                any(isinstance(c, list) and c and c[0] in fset for c in cards)
                or bool(turn_fids & fset)
                or bool(target_id and target_id in turn_iids)
                or bool(turn_aids & fset)
            ):
                turn.update(
                    status="forgotten",
                    question="",
                    answer="",
                    answer_literals=[],
                    citations=[],
                    uncertainty=[],
                    coverage=[],
                    provenance=[],
                    authorized_sources={},
                    v31_fact_ids=[],
                    v31_issue_ids=[],
                    v31_source_meeting_ids=[],
                    v31_structured=None,
                    v31_doc_ref=None,
                )
                turn.pop("artifact_receipt", None)
                turn.pop("artifact_ids", None)
                self.store._put(db, "wb_ask_turn", row_id, turn)

    def _purge_ask_turns_for_consent_revocation_in(self, db, project):
        for row_id, raw in db.execute(
            "SELECT id, data FROM records WHERE kind='wb_ask_turn' AND json_extract(data,'$.project')=?",
            (project,),
        ).fetchall():
            try:
                turn = json.loads(raw)
            except ValueError:
                continue
            if turn.get("status") == "forgotten":
                continue
            if turn.get("v31_requires_cross_meeting_assist") or turn.get("artifact_receipt"):
                turn.update(
                    status="forgotten",
                    question="",
                    answer="",
                    answer_literals=[],
                    citations=[],
                    uncertainty=[],
                    coverage=[],
                    provenance=[],
                    authorized_sources={},
                    v31_fact_ids=[],
                    v31_issue_ids=[],
                    v31_source_meeting_ids=[],
                    v31_structured=None,
                    v31_doc_ref=None,
                )
                turn.pop("artifact_receipt", None)
                turn.pop("artifact_ids", None)
                self.store._put(db, "wb_ask_turn", row_id, turn)

    def _record_cleanup_task_in(self, db, project, *, target_kind, target_id, label,
                                forgotten_ids=(), initiative_id=None, verify_immediately=True):
        cid = f"cln-{uuid4().hex[:12]}"
        now = time.time()
        # Note: store zero raw forgotten prose/subject in persistent cleanup record once forgotten;
        # keep only generic safe display label ("已忘掉事项" or system scope label).
        safe_label = "跨会辅助撤权清理" if target_kind == "consent_revocation" else "已忘掉事项记录"
        doc = {
            "id": cid,
            "kind": "cleanup_task",
            "project_id": project,
            "target_kind": target_kind,
            "target_id": target_id,
            "initiative_id": initiative_id if target_kind == "consent_revocation" else None,
            "label": safe_label,
            "status": "cleaning",
            "status_label": "已停止使用，正在清理",
            "forgotten_ids": list(forgotten_ids),
            "residual_checks": ["facts", "lookups", "issues", "reminders", "controls", "ask_turns", "view_cache"],
            "created_at": now,
            "updated_at": now,
            "verified_at": None,
        }
        self.store._put(db, _CONTROL, f"{project}:cleanup:{cid}", doc)
        if verify_immediately:
            doc = self._verify_single_cleanup_in(db, project, doc)
        return doc

    def _verify_single_cleanup_in(self, db, project, doc):
        if doc.get("status") == "cleaned":
            return doc
        fids = set(doc.get("forgotten_ids") or ())
        target_id = doc.get("target_id") or ""
        f_targets = fids | ({target_id} if target_id else set())
        residuals = []

        for fid in fids:
            f = self._read(db, _FACT, _entry_key(project, fid))
            if f and (f.get("status") != "forgotten" or f.get("value") or f.get("text") or f.get("evidence")):
                residuals.append(f"fact:{fid}")
            l_cnt = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                (_LOOKUP, f"{project}:f:{fid}:", f"{project}:f:{fid};"),
            ).fetchone()[0]
            if l_cnt > 0:
                residuals.append(f"lookup:{fid}")
            v10_l = self._read(db, _LOOKUP, f"{project}:v10:{fid}")
            if v10_l is not None:
                residuals.append(f"v10_lookup:{fid}")
            e = self._read(db, _ENTRY, _entry_key(project, fid))
            if e and (e.get("status") != "forgotten" or e.get("text") or e.get("groups")):
                residuals.append(f"entry:{fid}")

        if doc.get("target_kind") == "forget" and target_id:
            iss = self._read(db, _ISSUE, _entry_key(project, target_id))
            if iss and (not iss.get("forgotten") or iss.get("subject") or iss.get("owner_note")):
                residuals.append(f"issue:{target_id}")
            for ctrl_ns in ("neg_bind", "ignore", "undo"):
                for row_id, raw_ctrl in db.execute(
                    "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                    (_CONTROL, f"{project}:{ctrl_ns}:", f"{project}:{ctrl_ns};"),
                ):
                    try:
                        ctrl_doc = json.loads(raw_ctrl)
                    except ValueError:
                        continue
                    if {
                        ctrl_doc.get("wrong_target_id"),
                        ctrl_doc.get("target_id"),
                        ctrl_doc.get("issue_id"),
                        ctrl_doc.get("active_id"),
                    } & f_targets:
                        residuals.append(f"control:{row_id}")

        # Verify zero active reminders still cite any forgotten ID
        for _, raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            (_CONTROL, f"{project}:reminder:", f"{project}:reminder;"),
        ):
            rem = json.loads(raw)
            if rem.get("status") == "active" and (
                rem.get("active_id") in fids
                or (doc.get("target_kind") == "forget" and rem.get("issue_id") == target_id)
                or doc.get("target_kind") == "consent_revocation"
            ):
                residuals.append(f"reminder:{rem.get('id')}")

        # Verify zero un-forgotten wb_ask_turn rows still cite forgotten IDs / revoked consent
        for row_id, raw_turn in db.execute(
            "SELECT id, data FROM records WHERE kind='wb_ask_turn' AND json_extract(data,'$.project')=?",
            (project,),
        ):
            try:
                t = json.loads(raw_turn)
            except ValueError:
                continue
            if t.get("status") == "forgotten":
                continue
            if doc.get("target_kind") == "consent_revocation":
                if t.get("v31_requires_cross_meeting_assist") or t.get("artifact_receipt"):
                    residuals.append(f"ask_turn:{row_id}")
            else:
                cards = ((t.get("artifact_receipt") or {}).get("cards") or ())
                t_fids = set(t.get("v31_fact_ids") or ())
                t_iids = set(t.get("v31_issue_ids") or ())
                t_aids = {str(x) for x in (t.get("artifact_ids") or ())}
                if (
                    any(isinstance(c, list) and c and c[0] in fids for c in cards)
                    or bool(t_fids & fids)
                    or bool(target_id and target_id in t_iids)
                    or bool(t_aids & fids)
                ):
                    residuals.append(f"ask_turn:{row_id}")

        if residuals:
            doc["residuals"] = residuals
            doc["status"] = "cleaning"
            doc["status_label"] = "已停止使用，正在清理"
            doc["updated_at"] = time.time()
        else:
            now = time.time()
            doc.pop("residuals", None)
            doc["status"] = "cleaned"
            doc["status_label"] = "已完成受控清理核验"
            doc["verified_at"] = now
            doc["updated_at"] = now
        self.store._put(db, _CONTROL, f"{project}:cleanup:{doc['id']}", doc)
        return doc

    def _list_cleanups_in(self, db, project):
        prefix = f"{project}:cleanup:"
        upper = f"{project}:cleanup;"
        out = [
            json.loads(raw)
            for _, raw in db.execute(
                "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                (_CONTROL, prefix, upper),
            )
        ]
        out.sort(key=lambda c: (-float(c.get("created_at") or 0), c.get("id", "")))
        return out

    def list_cleanups(self, principal, *, verify=False):
        """Return async/verified forget & revocation cleanup tasks (GET /live/v2/business-memory/cleanups)."""
        if verify:
            return self.verify_cleanups(principal)
        with self.store.read_transaction() as db:
            project = self._owner(db, principal)
            items = self._list_cleanups_in(db, project)
            return {
                "cleanups": items,
                "has_cleaning": any(c.get("status") == "cleaning" for c in items),
            }

    def verify_cleanups(self, principal_or_project, cleanup_id=None):
        """Verify derived indexes/caches/turns are clean before advancing cleaning -> cleaned (M34 / M51)."""
        with self._view_cache_lock:
            self._view_cache.clear()
        with self.store.transaction() as db:
            project = (
                principal_or_project
                if isinstance(principal_or_project, str)
                else self._owner(db, principal_or_project)
            )
            items = self._list_cleanups_in(db, project)
            updated = []
            for doc in items:
                if cleanup_id and doc.get("id") != cleanup_id:
                    updated.append(doc)
                    continue
                updated.append(self._verify_single_cleanup_in(db, project, doc))
            self._bump_bm_epoch(db)
        ask = getattr(self.wb, "meeting_ask", None)
        if ask is not None and hasattr(ask, "refresh_artifact_turns"):
            ask.refresh_artifact_turns(project)
        return {
            "cleanups": updated,
            "has_cleaning": any(c.get("status") == "cleaning" for c in updated),
        }

    def recover_memory_job(self, principal, job_id, action, *, recipient_id=None, confirm_resend=False):
        """M50 categorized external fact-job check & recovery (never auto-resends outcome_unknown)."""
        require(
            action in {"check_outcome", "mark_completed", "confirm_resend", "resume_unsent", "cancel"},
            "不支持的任务恢复操作",
            400,
        )
        with self.store.transaction() as db:
            project = self._owner(db, principal)
            config = self._config(db, project)
            active_rid = self._extract_recipient_id(recipient_id) or config.get("recipient_id", "")
            key = job_id if ":" in str(job_id) and str(job_id).startswith(project + ":") else _entry_key(project, str(job_id))
            job = self._read(db, _FACT_JOB, key)
            require(job is not None, "事项提炼任务不存在", 404)
            mid = job["meeting_id"]
            meeting = self._meeting(db, project, mid)
            source = self._read(db, _SOURCE, key)

            persisted_facts = [
                f for f in self._project_rows(db, _FACT, project)
                if isinstance(f, dict) and f.get("meeting_id") == mid and f.get("status") == "active"
            ]
            d_state = job.get("dispatch_state") or "unsent"

            if action == "check_outcome":
                return {
                    "job_id": key,
                    "meeting_id": mid,
                    "status": job.get("status"),
                    "dispatch_state": d_state,
                    "error": job.get("error"),
                    "has_persisted_facts": bool(persisted_facts),
                    "persisted_fact_count": len(persisted_facts),
                    "recipient_matches": bool(active_rid and job.get("recipient_id") == active_rid),
                    "source_available": bool(meeting and meeting.get("state") == "ended" and not (source and source.get("excluded"))),
                }

            if action == "mark_completed":
                job.update(
                    status="done",
                    error=None,
                    dispatch_state="acknowledged_by_owner",
                    lease="",
                    dispatched=False,
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)
                self._bump_bm_epoch(db)
                return {"job_id": key, "status": "done", "dispatch_state": job["dispatch_state"]}

            if action == "cancel":
                job.update(
                    status="cancelled",
                    lease="",
                    dispatched=False,
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)
                self._bump_bm_epoch(db)
                return {"job_id": key, "status": "cancelled"}

            if action == "resume_unsent":
                require(
                    d_state == "unsent" and job.get("error") != "outcome_unknown",
                    "该任务上次外发结果未知，请先核对结果或明确确认重新发送",
                    409,
                )
                require(
                    meeting and meeting.get("state") == "ended" and not (source and source.get("excluded")),
                    "来源会议不可用或已被排除",
                    409,
                )
                require(
                    bool(config.get("enabled") and active_rid and config.get("recipient_id") == active_rid and job.get("recipient_id") == active_rid),
                    "接收方已变更或未启用业务记忆，请确认新接收方后重新发送",
                    409,
                )
                job.update(
                    status="queued",
                    error=None,
                    dispatch_state="unsent",
                    lease="",
                    dispatched=False,
                    epoch=config["epoch"],
                    after=time.time(),
                    updated_at=time.time(),
                )
                self.store._put(db, _FACT_JOB, key, job)
                self._bump_bm_epoch(db)
                return {"job_id": key, "status": "queued", "dispatch_state": "unsent"}

            # action == "confirm_resend"
            require(confirm_resend is True, "重新发送结果未知或跨接收方任务须显式确认 confirm_resend", 400)
            require(
                meeting and meeting.get("state") == "ended" and not (source and source.get("excluded")),
                "来源会议不可用或已被排除",
                409,
            )
            require(
                bool(config.get("enabled") and active_rid and config.get("recipient_id") == active_rid),
                "请先为当前接收方启用业务记忆",
                409,
            )
            require(
                not self.wb._is_meeting_local_only_active(meeting) and not self.wb._has_unapproved_local_only_segments(meeting),
                "本场包含未获准外发的仅本机受限内容",
                409,
            )
            self._authorize_source(db, key, meeting, config, automatic=False, existing_source=source)
            rescheduled = self._schedule_fact_job_in(
                db, meeting, explicit=True, force_retry_unknown=True,
            )
            require(rescheduled is not None, "该会议暂无可提炼的定稿转写", 409)
            self._bump_bm_epoch(db)
            return {"job_id": key, "status": rescheduled["status"], "dispatch_state": rescheduled["dispatch_state"]}

    def sync_minutes_correction(self, principal, meeting_id, payload):
        """Sync substantive owner minutes edits to memory without mutating historical transcript quotes (§08.3 / M14)."""
        data = payload.model_dump() if hasattr(payload, "model_dump") else dict(payload or {})
        edited_text = str(data.get("edited_text") or "").strip()
        baseline_text = str(data.get("baseline_text") or "").strip()
        req_scope = str(data.get("scope") or "").strip()
        req_issue_id = str(data.get("issue_id") or "").strip()
        dry_run = bool(data.get("dry_run"))
        require(bool(edited_text), "请提供修订后的纪要文本", 400)
        require(not contains_credential_instruction(edited_text), "不能将密钥或口令同步进长期记忆", 400)

        with self.store.transaction() as db:
            project = self._owner(db, principal)
            meeting = self._meeting(db, project, meeting_id)
            require(meeting and meeting.get("state") == "ended", "仅已结束会议可同步纪要修订", 409)
            require(not meeting.get("private_draft"), "单次授权的纪要不写入跨会记忆", 409)
            config = self._config(db, project)
            require(
                bool(config.get("enabled") and config.get("cross_meeting_assist")),
                "请先启用跨会辅助后再同步事项修订",
                409,
            )
            source_row = self._read(db, _SOURCE, _entry_key(project, meeting_id))
            require(not (source_row and source_row.get("excluded")), "本场已排除出跨会记忆", 409)

            if not baseline_text:
                from live.minutes_document import document_owner
                row = db.execute(
                    "SELECT body FROM wb_minutes_draft WHERE project=? AND mid=? AND owner=?",
                    (project, meeting_id, document_owner(meeting, principal["id"])),
                ).fetchone()
                baseline_text = (row[0] or "").strip() if row else ""

            # Locate target issue for this meeting / scope / aspect / edited text overlap
            all_facts = self._valid_project_v11_facts(db, project, config)
            target_fact = None
            req_aspect = self._normalize_aspect_slot(data.get("aspect_key")) if data.get("aspect_key") else ""
            if req_issue_id:
                candidates = [f for f in all_facts if f.get("issue_id") == req_issue_id and f.get("modality") == "confirmed"]
                candidates.sort(key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]))
                target_fact = candidates[-1] if candidates else None
            if target_fact is None and req_aspect:
                candidates = [
                    f for f in all_facts
                    if self._normalize_aspect_slot(f.get("aspect_key")) == req_aspect
                    and f.get("modality") == "confirmed"
                ]
                candidates.sort(key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]))
                target_fact = candidates[-1] if candidates else None
            if target_fact is None and all_facts:
                edit_fold = folded(edited_text)
                req_scope_norm = self._normalize_scope_slot(req_scope) if req_scope else ""
                m_inits = {f.get("initiative_id") for f in all_facts if f.get("meeting_id") == meeting_id and f.get("initiative_id")}

                def _score_fact(f):
                    sc = 0
                    if m_inits and f.get("initiative_id") in m_inits:
                        sc += 20
                    elif _has((f.get("initiative") or f.get("subject") or "")[:2], meeting.get("title", "")):
                        sc += 15
                    if f.get("modality") == "confirmed":
                        sc += 10
                    if req_scope_norm and self._normalize_scope_slot(f.get("scope", "")) == req_scope_norm:
                        sc += 8
                    u = self._normalize_v11_unit(f.get("unit"), f.get("value") or "")
                    if u and u in edited_text:
                        sc += 12
                    subj = str(f.get("subject") or "")
                    for gram in {subj[i:i + 2] for i in range(max(0, len(subj) - 1))}:
                        if len(gram) == 2 and gram in edit_fold:
                            sc += 3
                    return (sc, f.get("occurred_at") or "", f.get("known_at") or "", f["id"])

                scored = sorted(all_facts, key=_score_fact)
                best = scored[-1]
                best_iid = best["issue_id"]
                confirmed_in_best = [
                    f for f in all_facts if f.get("issue_id") == best_iid and f.get("modality") == "confirmed"
                ]
                confirmed_in_best.sort(key=lambda x: (x.get("occurred_at") or "", x.get("known_at") or "", x["id"]))
                target_fact = confirmed_in_best[-1] if confirmed_in_best else best

            if target_fact is None:
                return {"substantive_change": False, "synced": False, "reason": "no_matching_issue"}

            target_scope = req_scope or target_fact.get("scope") or ""
            target_scope_slot = self._normalize_scope_slot(target_scope)

            def _scope_lines_signature(text):
                lines = [ln.strip() for ln in re.split(r"[\r\n]+", text or "") if ln.strip()]
                if target_scope_slot:
                    matching = []
                    for ln in lines:
                        ln_clean = re.sub(r"^[\s#*>\-\d.、]+", "", ln)
                        has_prod = any(k in ln_clean for k in ("生产", "线上"))
                        has_test = any(k in ln_clean for k in ("测试", "沙箱", "联调"))
                        if target_scope_slot == "production":
                            if has_prod or not has_test:
                                if has_prod:
                                    matching.append(ln_clean)
                        elif target_scope_slot == "testing":
                            if has_test and not has_prod:
                                matching.append(ln_clean)
                        elif _has(target_scope, ln_clean):
                            matching.append(ln_clean)
                    scoped_text = " ".join(matching)
                else:
                    scoped_text = " ".join(re.sub(r"^[\s#*>\-\d.、]+", "", ln) for ln in lines)
                norm_body = _canonical(scoped_text)
                figs = sorted(_extract_figures(scoped_text))
                pcts = sorted(extract_percentages(scoped_text))
                neg = bool(_NEGATED.search(folded(scoped_text)))
                quals = sorted(k for k in ("扩容位", "售后除外", "免检", "作废", "暂停") if k in scoped_text)
                return {
                    "scoped_text": scoped_text.strip(),
                    "norm_body": norm_body,
                    "figures": figs,
                    "percentages": pcts,
                    "negated": neg,
                    "qualifiers": quals,
                }

            base_sig = _scope_lines_signature(baseline_text) if baseline_text else {
                "scoped_text": target_fact.get("value") or "",
                "norm_body": _canonical(target_fact.get("value") or ""),
                "figures": sorted(_extract_figures(target_fact.get("value") or "")),
                "percentages": sorted(extract_percentages(target_fact.get("value") or "")),
                "negated": bool(_NEGATED.search(folded(target_fact.get("value") or ""))),
                "qualifiers": sorted(
                    k for k in ("扩容位", "售后除外", "免检", "作废", "暂停")
                    if k in self._render_v11_card_text(target_fact)
                ),
            }
            edit_sig = _scope_lines_signature(edited_text)

            # Pure formatting/whitespace or edits strictly in another environment (e.g. 测试环境) produce zero diff on target scope!
            if not edit_sig["scoped_text"] or (
                base_sig["figures"] == edit_sig["figures"]
                and base_sig["percentages"] == edit_sig["percentages"]
                and base_sig["negated"] == edit_sig["negated"]
                and base_sig["qualifiers"] == edit_sig["qualifiers"]
                and (base_sig["norm_body"] == edit_sig["norm_body"] or not baseline_text and not edit_sig["figures"])
            ):
                return {
                    "substantive_change": False,
                    "synced": False,
                    "reason": "formatting_or_different_scope_only",
                }

            proposed_value = edit_sig["scoped_text"][:240]
            diff_summary = {
                "issue_id": target_fact["issue_id"],
                "subject": target_fact.get("subject") or target_fact.get("initiative"),
                "aspect_key": target_fact["aspect_key"],
                "scope": target_scope,
                "previous_fact_id": target_fact["id"],
                "previous_value": self._render_v11_card_text(target_fact),
                "proposed_value": proposed_value,
            }
            if dry_run:
                return {
                    "substantive_change": True,
                    "synced": False,
                    "diff": diff_summary,
                }

            # Anchor to a finalized non-disputed segment of this meeting WITHOUT altering its quote text!
            ordered_segs = self._ordered_segments(db, meeting_id)
            anchor_sid = data.get("anchor_segment_id")
            anchor_seg = next((s for s in ordered_segs if s["segment_id"] == anchor_sid), None) if anchor_sid else None
            if anchor_seg is None and ordered_segs:
                anchor_seg = ordered_segs[-1]
            ev_list = list(target_fact.get("evidence") or ())
            if anchor_seg is not None:
                ev_doc = self._make_v11_evidence_ref(meeting_id, "m1", anchor_seg, anchor_seg["text"])
                ev_list = [{k: v for k, v in ev_doc.items() if k != "_quote"}]

            source = self._authorize_source(
                db, _entry_key(project, meeting_id), meeting, config, automatic=False, existing_source=source_row,
            )
            now = time.time()
            known_iso = self._iso_from_ts(now)
            eff_date = self._date_prefix(meeting.get("occurred_at"), _today(now))
            rev_id = f"fact-mincorr-{uuid4().hex[:12]}"
            rendered = self._render_v11_card_text({
                "subject": target_fact.get("subject"),
                "initiative": target_fact.get("initiative"),
                "value": proposed_value,
                "qualifiers": [],
            })
            slot_peers = [
                f for f in all_facts
                if f.get("issue_id") == target_fact.get("issue_id")
                and self._normalize_aspect_slot(f.get("aspect_key")) == self._normalize_aspect_slot(target_fact.get("aspect_key"))
                and self._normalize_scope_slot(f.get("scope", "")) == target_scope_slot
                and f.get("modality") == "confirmed"
            ] or [target_fact]
            replace_changes = [
                {
                    "relation": "replace",
                    "target": peer["id"],
                    "target_gen": "v11",
                    "aspect_key": target_fact["aspect_key"],
                }
                for peer in slot_peers
            ]
            new_fact = {
                **target_fact,
                "id": rev_id,
                "version": 1,
                "meeting_id": meeting_id,
                "scope": target_scope,
                "scope_slot": target_scope_slot,
                "value": proposed_value,
                "numeric_value": None,
                "qualifiers": [],
                "text": rendered,
                "origin": "corrected",
                "source_kind": "owner_minutes_correction",
                "modality": "confirmed",
                "changes": replace_changes,
                "occurred_at": meeting.get("occurred_at") or known_iso,
                "effective_from": eff_date,
                "effective_from_explicit": True,
                "has_explicit_effective_window": True,
                "time_source": "user_confirmed",
                "time_precision": "day",
                "time_trusted": True,
                "known_at": known_iso,
                "evidence": ev_list,
                "evidence_ids": [e["ref"] for e in ev_list],
                "grant_id": source["grant_id"],
                "created_at": now,
                "updated_at": now,
            }
            self.store._put(db, _FACT, _entry_key(project, rev_id), new_fact)
            self._sync_v11_fact_seg_ref_in(db, project, new_fact)
            self._index_v11_fact_lookups_in(db, project, new_fact)
            for peer in slot_peers:
                self._retire_v11_target_in(
                    db, project, peer,
                    relation="replace", by_fact_id=rev_id, effective_on=eff_date, actor_origin="corrected",
                )
            self._touch_v11_issue_in(db, project, new_fact)
            self._bump_memory(db, project)
            return {
                "substantive_change": True,
                "synced": True,
                "fact_id": rev_id,
                "replaced_fact_id": target_fact["id"],
                "diff": diff_summary,
            }
