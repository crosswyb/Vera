"""Production local-only speaker diarization and voiceprint recognition metadata service.

Privacy & architecture invariants:
- Strictly local loopback owner/agent boundary; never sends audio or voiceprint templates over HTTP.
- Default OFF (explicit owner opt-in required).
- Suggestion-only voiceprint matching: suggestions never auto-confirm and never mutate canonical
  anonymous wb_segment rows, summaries, search/Ask LLM context, or default exports.
- Preview-only confirmation law (V1.2 L91): only the exact previewed segment set confirmed by the
  human owner receives confirmed real-name attribution and enters named_export. Subsequent live
  utterances in the same group remain tentative_group until explicitly confirmed.
- Native DesktopHost + SpeakerWorker own all CoreML inference, AES-GCM SpeakerVault blobs, and
  Keychain keys. Python stores only opaque profile/sample/group metadata and owner-confirmed labels.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import weakref
from bisect import bisect_left
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Callable, Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.recording_archive import route_intervals, audio_file_identity, logical_track_duration, merged_audio_fallback_track, same_persisted_identity
from live.speaker_attribution import LOCAL_CLIENTS, _get
from live.store import LiveError, match_if_none_match, require

_LOG = logging.getLogger(__name__)
_COHORT_CONN_TOKEN_COUNTER = itertools.count(1)


def _is_readonly_sqlite_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    readonly_code = getattr(sqlite3, "SQLITE_READONLY", 8)
    if code is not None and (code == readonly_code or (code & 0xFF) == readonly_code):
        return True
    return "readonly" in str(exc).lower()

SETTINGS_KIND = "wb_voice_local_settings"
MEETING_KIND = "wb_voice_local_meeting"
PROFILE_KIND = "wb_voice_local_profile"
SAMPLE_KIND = "wb_voice_local_sample"
UNDO_KIND = "wb_voice_local_undo"
LIVE_SEG_KIND = "wb_voice_local_live_seg"

# Older checkpoints may encode the schema number as text or contain an
# interrupted capture grant without a session identifier.
_LEGACY_CAPTURE_WHERE = """kind='wb_voice_local_meeting' AND (
    (json_type(data, '$.schema_version')='text' AND CAST(json_extract(data, '$.schema_version') AS INTEGER)<3)
    OR (json_type(data, '$.active_live_session')='object'
        AND json_extract(data, '$.active_live_session.session_id') IS NULL)
)"""

OPAQUE_ID = r"^[a-f0-9]{32}$"
GROUP_ID = r"^[A-Za-z0-9_-]{1,64}$"
SESSION_ID = r"^[A-Za-z0-9_-]{1,96}$"
UUID_RE = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"

DAY_SECONDS = 86400
MAX_PROFILES = 30
MAX_SAMPLES_PER_PROFILE = 10
MAX_UNDO_HISTORY = 20
MAX_ANALYZE_SEGMENTS = 8000
QUEUED_JOB_TTL_SECONDS = 60.0
RUNNING_LEASE_SECONDS = 45.0
SCHEMA_VERSION = 3
UNAVAILABLE = "本机发言人识别不可用"
DEFAULT_MODEL_GENERATION = "C01E0001-7EAB-44F3-B082-000000008201"


def _clean_display_name(raw: str | None) -> str:
    if not isinstance(raw, str):
        raise ValueError("称呼不能为空")
    text = raw.strip()
    if not text or len(text) > 40 or any(unicodedata.category(c).startswith("C") for c in text):
        raise ValueError("称呼需为 1–40 个有效字符")
    return text


def _normalize_profile_name(raw: str | None) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", raw or "")).strip().casefold()


_PROJECT_INDEXED_KINDS = ("member", MEETING_KIND, PROFILE_KIND, SAMPLE_KIND)


def _all_by_project(db, kind: str, project_id: str) -> list[tuple[str, dict]]:
    if kind in _PROJECT_INDEXED_KINDS:
        rows = db.execute(
            """SELECT id, data FROM records
               WHERE kind IN ('member','wb_voice_local_meeting','wb_voice_local_profile','wb_voice_local_sample')
                 AND kind=? AND json_extract(data,'$.project_id')=?""",
            (kind, project_id),
        )
    else:
        rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=?",
            (kind, project_id),
        )
    return [(k, json.loads(raw)) for k, raw in rows]


def _active_meetings_by_project(db, project_id: str) -> list[tuple[str, dict]]:
    rows = db.execute(
        """SELECT id, data FROM records
           WHERE kind='wb_voice_local_meeting'
             AND json_extract(data, '$.project_id')=?
             AND (
                 json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                 OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
             )""",
        (project_id,),
    )
    return [(k, json.loads(raw)) for k, raw in rows]


def _active_samples_by_project(db, project_id: str) -> list[tuple[str, dict]]:
    rows = db.execute(
        """SELECT id, data FROM records
           WHERE kind='wb_voice_local_sample'
             AND json_extract(data, '$.project_id')=?
             AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')""",
        (project_id,),
    )
    return [(k, json.loads(raw)) for k, raw in rows]


def _active_profiles_by_project(db, project_id: str) -> list[tuple[str, dict]]:
    rows = db.execute(
        """SELECT id, data FROM records
           WHERE kind='wb_voice_local_profile'
             AND json_extract(data, '$.project_id')=?
             AND json_extract(data, '$.state') != 'forgotten'""",
        (project_id,),
    )
    return [(k, json.loads(raw)) for k, raw in rows]


def _has_cleanup_pending_sample(db, project_id: str) -> bool:
    row = db.execute(
        """SELECT 1 FROM records
           WHERE kind='wb_voice_local_sample'
             AND json_extract(data, '$.project_id')=?
             AND json_extract(data, '$.state')='cleanup_pending'
             AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')
           LIMIT 1""",
        (project_id,),
    ).fetchone()
    return row is not None


def _load_live_seg_overlays(db, mid: str) -> dict[str, dict]:
    rows = db.execute(
        "SELECT data FROM records WHERE kind=? AND id>=? AND id<?",
        (LIVE_SEG_KIND, mid + ":", mid + ";"),
    )
    out: dict[str, dict] = {}
    for (raw,) in rows:
        doc = json.loads(raw)
        sid = doc.get("segment_id")
        info = doc.get("info")
        if sid and isinstance(info, dict):
            out[sid] = info
    return out


def _merge_sorted_intervals(
    raw_intervals: list[tuple[int, int]],
) -> tuple[list[int], list[int], list[tuple[int, int]]]:
    """Merge strictly overlapping s < e intervals into sorted (starts, ends) plus rare s >= e."""
    valid: list[tuple[int, int]] = []
    degen: list[tuple[int, int]] = []
    for s, e in raw_intervals:
        if s < e:
            valid.append((s, e))
        else:
            degen.append((s, e))
    if not valid:
        return [], [], degen
    valid.sort()
    starts: list[int] = []
    ends: list[int] = []
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s < cur_e:
            if e > cur_e:
                cur_e = e
        else:
            starts.append(cur_s)
            ends.append(cur_e)
            cur_s, cur_e = s, e
    starts.append(cur_s)
    ends.append(cur_e)
    return starts, ends, degen


def _intervals_overlap(
    starts: list[int],
    ends: list[int],
    degen: list[tuple[int, int]],
    s1: int,
    e1: int,
    raw_valid: list[tuple[int, int]] | None = None,
) -> bool:
    if starts:
        idx = bisect_left(ends, s1 + 1)
        if idx < len(starts) and starts[idx] < e1:
            if s1 <= e1:
                return True
            if raw_valid is not None:
                for s2, e2 in raw_valid:
                    if s2 >= e1:
                        break
                    if s1 < e2:
                        return True
    if degen:
        for s2, e2 in degen:
            if s2 < e1 and s1 < e2:
                return True
    return False


def _sha256_json(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _segment_basis(segment: dict | None) -> list | None:
    """The original acoustic window, independent of spelling and physical archive format."""
    if not segment:
        return None
    epoch = segment.get("capture_epoch") or segment.get("epoch")
    source = segment.get("original_source") or segment.get("source")
    start, end = segment.get("audio_start_ms"), segment.get("audio_end_ms")
    if (not epoch or source not in {"microphone", "system", "file"}
            or type(start) is not int or type(end) is not int or not 0 <= start < end):
        return None
    return [epoch, source, start, end]


def _audio_stamp(segment: dict) -> dict:
    # Revision stays fixed on spelling-only updates. A recut back to the same
    # interval is still a new decision, even if no consumer saw the middle cut.
    return {"basis": _segment_basis(segment), "acoustic_revision": segment.get("acoustic_revision", 0)}


def _consent_generations(settings: dict, mstate: dict) -> dict:
    return {
        "global_consent_gen": settings["global_consent_gen"],
        "consent_gen": mstate["consent_gen"],
    }


def _history_generations(settings: dict, mstate: dict) -> dict:
    return {
        **_consent_generations(settings, mstate),
        "analysis_gen": mstate["analysis_gen"],
        "live_gen": mstate["live_gen"],
    }


def _undo_entry_generations(entry: dict) -> dict:
    return {
        "global_consent_gen": entry.get("global_consent_gen"),
        "consent_gen": entry.get("consent_gen"),
        "analysis_gen": entry.get("analysis_gen"),
        "live_gen": entry.get("live_gen"),
    }


def _can_undo(settings: dict, mstate: dict) -> bool:
    if not (settings["enabled"] and mstate.get("enabled")):
        return False
    history = mstate.get("history")
    if history:
        top = history[-1]
    else:
        meta = mstate.get("undo_meta")
        if not meta or not meta.get("count"):
            return False
        top = meta.get("top_gens") or {}
    return all(top.get(key) == value for key, value in _history_generations(settings, mstate).items())


def _require_token(actual: str | None, expected: str | None) -> None:
    require(
        actual and expected and hmac.compare_digest(actual.encode(), expected.encode()),
        "发言或声音组已更新，请刷新后重新核对",
        409,
        code="speaker_state_conflict",
    )


def _require_enabled(settings: dict, mstate: dict) -> None:
    require(settings["enabled"] and mstate.get("enabled"), "请先开启本场发言人识别", 409, code="speaker_disabled")


def _same_stored_name(first: dict, second: dict) -> bool:
    # Two different forgotten profiles can project to the same text and a missing public ID.
    return (first.get("display_name"), first.get("profile_id")) == (second.get("display_name"), second.get("profile_id"))


GROUP_ACTIONS = {
    "name_group", "clear_group", "confirm_suggestion", "reject_suggestion",
    "confirm_legacy_group", "clear_legacy_group", "confirm_tentative_group",
}
SEGMENT_ACTIONS = {
    "name_segment", "clear_segment", "confirm_legacy_segment", "clear_legacy_segment", "confirm_tentative_segment",
}
HISTORY_DICT_FIELDS = (
    "group_labels", "confirmed_segments", "segment_overrides", "group_suggestions",
    "legacy_review_groups", "legacy_review_segments",
)
HISTORY_FIELDS = (*HISTORY_DICT_FIELDS, "rejection_records")


def _build_undo_delta(
    before_dicts: dict[str, dict],
    before_rej: list,
    mstate: dict,
    gens: dict,
) -> dict:
    put: dict[str, dict] = {}
    delete: dict[str, list[str]] = {}
    for field in HISTORY_DICT_FIELDS:
        old_d = before_dicts[field]
        new_d = mstate[field]
        f_put: dict = {}
        f_del: list[str] = []
        for k, old_v in old_d.items():
            if k not in new_d:
                f_put[k] = old_v
            else:
                new_v = new_d[k]
                if new_v is not old_v and new_v != old_v:
                    f_put[k] = old_v
        for k in new_d:
            if k not in old_d:
                f_del.append(k)
        if f_put:
            put[field] = f_put
        if f_del:
            delete[field] = f_del

    entry: dict = {"format": "delta_v1", **gens}
    if put:
        entry["put"] = put
    if delete:
        entry["delete"] = delete
    new_rej = mstate["rejection_records"]
    if len(new_rej) >= len(before_rej) and new_rej[:len(before_rej)] == before_rej:
        if len(new_rej) != len(before_rej):
            entry["rejection_records_len"] = len(before_rej)
    else:
        entry["rejection_records"] = deepcopy(before_rej)
    return entry


def _apply_undo_entry(mstate: dict, entry: dict) -> None:
    if entry.get("format") == "delta_v1":
        del_map = entry.get("delete") or {}
        put_map = entry.get("put") or {}
        for field, keys in del_map.items():
            target = mstate[field]
            for k in keys:
                target.pop(k, None)
        put_leg = put_map.get("legacy_review_segments") or {}
        for field in ("confirmed_segments", "segment_overrides"):
            for sid in del_map.get(field) or ():
                if sid not in put_leg:
                    cur_rev = mstate["legacy_review_segments"].get(sid)
                    if cur_rev and cur_rev.get("reason") == "audio_window_changed":
                        mstate["legacy_review_segments"].pop(sid, None)
        for field, mapping in put_map.items():
            mstate[field].update(mapping)
        if "rejection_records_len" in entry:
            mstate["rejection_records"] = mstate["rejection_records"][:int(entry["rejection_records_len"])]
        elif "rejection_records" in entry:
            mstate["rejection_records"] = entry["rejection_records"]
    else:
        for key in HISTORY_FIELDS:
            mstate[key] = entry[key]


class SpeakerLocalSettingsUpdate(Contract):
    enabled: bool
    auto_enable_new_meetings: bool = False
    live_suggestions_enabled: bool = True


class MeetingSpeakerConsent(Contract):
    enabled: bool
    match_enabled: bool | None = None


class MeetingAnalyzeRequest(Contract):
    match_enabled: bool | None = None
    include_history: bool = False
    expected_consent_token: str | None = Field(default=None, max_length=128)


class NativeLiveBoundary(Contract):
    capture_epoch: str = Field(min_length=1, max_length=120)
    live_session_id: str = Field(pattern=SESSION_ID)
    authorized_start_frames: dict[Literal["system", "microphone"], int] | None = None


class MeetingLabelAction(Contract):
    remember_days: Literal[30, 90, 180, 365] | None = None
    voice_scope_token: str | None = Field(default=None, min_length=24, max_length=24)
    action: Literal[
        "name_group",
        "name_segment",
        "clear_group",
        "clear_segment",
        "merge_groups",
        "confirm_suggestion",
        "reject_suggestion",
        "confirm_legacy_group",
        "clear_legacy_group",
        "confirm_legacy_segment",
        "clear_legacy_segment",
        "confirm_tentative_group",
        "confirm_tentative_segment",
        "confirm_all_tentative",
        "undo",
    ]
    group_id: str | None = Field(default=None, pattern=GROUP_ID)
    target_group_id: str | None = Field(default=None, pattern=GROUP_ID)
    segment_id: str | None = Field(default=None, min_length=1, max_length=240)
    display_name: str | None = Field(default=None, max_length=60)
    profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    expected_group_token: str | None = Field(default=None, min_length=8, max_length=64)
    expected_target_group_token: str | None = Field(default=None, min_length=8, max_length=64)
    expected_segment_token: str | None = Field(default=None, min_length=8, max_length=64)
    expected_tentative_token: str | None = Field(default=None, min_length=8, max_length=64)

    @model_validator(mode="after")
    def validate_fields(self):
        if self.remember_days and self.action not in {"name_group", "name_segment"}:
            raise ValueError("仅命名时可同时登记声纹")
        if self.action == "confirm_all_tentative":
            if any(
                val is not None
                for val in (
                    self.group_id,
                    self.target_group_id,
                    self.segment_id,
                    self.display_name,
                    self.profile_id,
                    self.expected_group_token,
                    self.expected_target_group_token,
                    self.expected_segment_token,
                )
            ):
                raise ValueError("批量确认新增发言不能同时提交单组或单句参数")
            if not self.expected_tentative_token:
                raise ValueError("缺少待核对发言整体状态校验令牌")
            return self
        if self.expected_tentative_token is not None:
            raise ValueError("仅批量确认操作允许提交待核对整体状态令牌")
        if self.action in {"name_group", "name_segment"}:
            self.display_name = _clean_display_name(self.display_name)
        if self.action in GROUP_ACTIONS:
            if self.segment_id is not None or self.expected_segment_token is not None:
                raise ValueError("单句操作不能同时提交声音组操作")
            if not self.group_id:
                raise ValueError("需要指定声音组")
            if not self.expected_group_token:
                raise ValueError("缺少声音组状态校验令牌")
        if self.action == "confirm_suggestion":
            if not self.profile_id:
                raise ValueError("确认声纹建议必须指定候选档案")
        if self.action in SEGMENT_ACTIONS:
            if self.group_id is not None or self.expected_group_token is not None:
                raise ValueError("单句操作只能提交原话校验令牌")
            if not self.segment_id:
                raise ValueError("需要指定发言段落")
            if not self.expected_segment_token:
                raise ValueError("缺少段落状态校验令牌")
        if self.action == "merge_groups":
            if not self.group_id or not self.target_group_id or self.group_id == self.target_group_id:
                raise ValueError("合并需指定两个不同的声音组")
            if not self.expected_group_token or not self.expected_target_group_token:
                raise ValueError("合并声音组必须校验源与目标两组状态令牌")
        return self


class ProfileEnrollRequest(Contract):
    meeting_id: str = Field(min_length=1, max_length=120)
    segment_id: str = Field(min_length=1, max_length=240)
    expected_segment_token: str = Field(min_length=8, max_length=64)
    group_id: str | None = Field(default=None, pattern=GROUP_ID)
    expected_group_token: str | None = Field(default=None, min_length=8, max_length=64)
    profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    display_name: str | None = Field(default=None, max_length=60)
    expiry_days: Literal[30, 90, 180, 365] = 180
    consent_confirmed: bool

    @model_validator(mode="after")
    def validate_target(self):
        if not self.consent_confirmed:
            raise ValueError("请先确认同意使用所选原音登记声纹")
        if bool(self.group_id) != bool(self.expected_group_token):
            raise ValueError("通过声音组登记时必须同时校验声音组与原话")
        if not self.profile_id:
            self.display_name = _clean_display_name(self.display_name)
        elif self.display_name is not None:
            self.display_name = _clean_display_name(self.display_name)
        return self


class ProfileUpdateRequest(Contract):
    action: Literal["rename", "pause", "resume", "forget"]
    display_name: str | None = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def validate_rename(self):
        if self.action == "rename":
            self.display_name = _clean_display_name(self.display_name)
        return self


class NativeSampleReceipt(Contract):
    sample_version: int = Field(ge=1)
    outcome: Literal["active", "failed", "removed", "unallocated", "await_file", "unsuitable"]
    model_generation: str | None = Field(default=None, pattern=UUID_RE)
    voiced_ms: int | None = Field(default=None, ge=0, le=600_000)
    error: str | None = Field(default=None, max_length=300)
    conflict_profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)


class NativeAnalyzedSegment(Contract):
    segment_id: str = Field(min_length=1, max_length=240)
    epoch: str | None = Field(default=None, min_length=1, max_length=96)
    source: Literal["microphone", "system", "file", "merged"]
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=7_200_000)
    enroll_eligible: bool | None = None


class NativeVaultHealthReport(Contract):
    vault_cohort_digest: str = Field(pattern=OPAQUE_ID)
    status: Literal["ready", "vault_missing", "key_unavailable", "sample_unreadable"]
    unsigned_standard_workspace: bool = False
    colliding_profiles: list[list[str]] = Field(default_factory=list, max_length=512)

    @model_validator(mode="after")
    def validate_pairs(self):
        cleaned: list[list[str]] = []
        seen: set[tuple[str, str]] = set()
        for pair in self.colliding_profiles:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(x, str) and len(x) == 32 and all(c in "0123456789abcdef" for c in x) for x in pair)
                or pair[0] == pair[1]
            ):
                raise ValueError("colliding_profiles 必须为两个不同 32 位小写十六进制档案编号对")
            ordered = (pair[0], pair[1]) if pair[0] < pair[1] else (pair[1], pair[0])
            if ordered not in seen:
                seen.add(ordered)
                cleaned.append([ordered[0], ordered[1]])
        cleaned.sort()
        self.colliding_profiles = cleaned
        return self


class NativeGroupSuggestion(Contract):
    profile_id: str = Field(pattern=OPAQUE_ID)
    confidence_band: Literal["high", "medium"] = "medium"


class NativeAnalyzeHeartbeat(Contract):
    claim_token: str = Field(min_length=8, max_length=128)


class NativeAnalyzeDiagnostics(Contract):
    engine_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    payload_bytes: int | None = Field(default=None, ge=0, le=10_000_000)
    exit_code: int | None = Field(default=None, ge=-1000, le=1000)
    http_status: int | None = Field(default=None, ge=0, le=999)
    stage: str | None = Field(default=None, max_length=64)


class NativeAnalyzeComplete(Contract):
    ok: bool
    claim_token: str | None = Field(default=None, min_length=8, max_length=128)
    segments: list[NativeAnalyzedSegment] = Field(default_factory=list, max_length=MAX_ANALYZE_SEGMENTS)
    group_suggestions: dict[str, NativeGroupSuggestion] = Field(default_factory=dict)
    used_match_snapshot_digest: str | None = Field(default=None, max_length=128)
    diagnostics: NativeAnalyzeDiagnostics | None = None
    error: str | None = Field(default=None, max_length=300)


class NativeLiveSegment(Contract):
    capture_epoch: str = Field(min_length=1, max_length=96)
    live_session_id: str = Field(pattern=SESSION_ID)
    source: Literal["microphone", "system"]
    segment_id: str = Field(min_length=1, max_length=240)
    revision: int = Field(ge=1)
    audio_start_ms: int = Field(ge=0)
    audio_end_ms: int = Field(ge=1)
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=7_200_000)
    enroll_eligible: bool | None = None
    merged_groups: list[str] = Field(default_factory=list, max_length=64)
    clear_group_suggestion: bool = False
    suggested_profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    confidence_band: Literal["high", "medium"] | None = None
    used_match_snapshot_digest: str | None = Field(default=None, max_length=128)


class SpeakerLocalService:
    def __init__(self, wb, now=time.time):
        self.wb = wb
        self.now = now
        self.on_work_available: Callable[[], None] | None = None
        self._verified_imports: dict[tuple[str, str], list[int]] = {}
        self._vault_health: dict[tuple[str, str], dict] = {}
        # GC during a cache update may run an old reader's cohort finalizer
        # on the same thread. It needs the same lock to evict that reader.
        self._cache_lock = threading.RLock()
        self._cache_version = -1
        self._reconcile_boot = getattr(wb, "boot_id", None) or secrets.token_hex(16)
        self._sample_cohort_cache: dict[tuple[int, str, str], tuple[int, dict]] = {}
        self._cohort_conn_tokens: set[int] = set()
        self._meeting_view_cache: OrderedDict[tuple, tuple[dict, float, float, int]] = OrderedDict()
        self._meeting_view_keys_by_scope: dict[tuple[str, str, str], tuple] = {}
        self._meeting_view_entry_bytes: dict[tuple, int] = {}
        self._meeting_view_cache_bytes = 0
        self._replay_state_cache: OrderedDict[str, tuple[str, dict, int]] = OrderedDict()
        self._replay_state_cache_bytes = 0
        self._ensure_indexes()

    def _wake_after_commit(self, db) -> None:
        notify = self.on_work_available
        if notify is not None:
            self.wb.store.notify_after_commit(db, notify)

    _MEETING_VIEW_CACHE_MAXSIZE = 32
    _MEETING_VIEW_CACHE_MAX_BYTES = 16 * 1024 * 1024
    _REPLAY_STATE_CACHE_MAXSIZE = 4
    _REPLAY_STATE_CACHE_MAX_BYTES = 8 * 1024 * 1024

    @staticmethod
    def _estimate_meeting_view_bytes(view: dict) -> int:
        segs = view.get("segments")
        groups = view.get("groups")
        n_segs = len(segs) if isinstance(segs, dict) else 0
        n_groups = len(groups) if isinstance(groups, list) else 0
        return 4096 + n_segs * 2048 + n_groups * 1024

    def _evict_meeting_view_key_locked(self, key: tuple) -> None:
        if self._meeting_view_cache.pop(key, None) is not None:
            self._meeting_view_cache_bytes = max(
                0, self._meeting_view_cache_bytes - self._meeting_view_entry_bytes.pop(key, 0)
            )
        scope = key[1:4]
        if self._meeting_view_keys_by_scope.get(scope) == key:
            self._meeting_view_keys_by_scope.pop(scope, None)

    @staticmethod
    def _evict_cohort_conn(service_ref, token: int) -> None:
        svc = service_ref()
        if svc is None:
            return
        with svc._cache_lock:
            svc._cohort_conn_tokens.discard(token)
            stale = [k for k in svc._sample_cohort_cache if k[0] == token]
            for k in stale:
                svc._sample_cohort_cache.pop(k, None)

    def _cohort_conn_token(self, db) -> int | None:
        token = getattr(db, "_sl_cohort_conn_token", None)
        if token is not None:
            return token
        token = next(_COHORT_CONN_TOKEN_COUNTER)
        try:
            setattr(db, "_sl_cohort_conn_token", token)
        except AttributeError:
            return None
        return token

    @staticmethod
    def _clone_meeting_view(view: dict) -> dict:
        out = view.copy()
        out["analysis"] = view["analysis"].copy()
        out["groups"] = [g.copy() for g in view["groups"]]
        out["segments"] = {k: s.copy() for k, s in view["segments"].items()}
        return out

    def _ensure_indexes(self) -> None:
        store = getattr(self.wb, "store", None)
        if store is None or not hasattr(store, "read_transaction") or not hasattr(store, "transaction"):
            return
        needed = {
            "idx_spk_active_mtgs",
            "idx_spk_analysis_job_id",
            "idx_spk_legacy_schema",
            "idx_spk_legacy_capture",
            "idx_spk_live_seg",
            "idx_spk_sample_state",
            "idx_spk_active_profiles",
        }
        try:
            with store.read_transaction() as db:
                existing = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' "
                        "AND name GLOB 'idx_spk_*'"
                    )
                }
                has_cascade_trg = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_spk_meeting_del_cascade'"
                ).fetchone() is not None
                has_stat1 = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
                ).fetchone() is not None
                analyzed = (
                    {
                        row[0]
                        for row in db.execute(
                            "SELECT idx FROM sqlite_stat1 "
                            "WHERE idx GLOB 'idx_spk_*'"
                        )
                    }
                    if has_stat1
                    else needed
                )
            # Empty recovery indexes normally have no sqlite_stat1 row.
            hot_indexes = {"idx_spk_active_mtgs", "idx_spk_sample_state", "idx_spk_active_profiles"}
            if needed <= existing and has_cascade_trg and (not has_stat1 or hot_indexes <= analyzed):
                return
            with store.transaction() as db:
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_active_mtgs
                       ON records(json_extract(data, '$.project_id'), id)
                       WHERE kind='wb_voice_local_meeting'
                         AND (
                             json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                             OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
                         )"""
                )
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_analysis_job_id
                       ON records(json_extract(data,'$.project_id'), json_extract(data,'$.analysis_job.job_id'))
                       WHERE kind='wb_voice_local_meeting'
                         AND json_extract(data,'$.analysis_job.job_id') IS NOT NULL"""
                )
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_legacy_schema
                       ON records(id)
                       WHERE kind='wb_voice_local_meeting'
                         AND COALESCE(json_extract(data, '$.schema_version'), 0) < 3"""
                )
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_spk_legacy_capture ON records(id) WHERE {_LEGACY_CAPTURE_WHERE}")
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_live_seg
                       ON records(id)
                       WHERE kind='wb_voice_local_live_seg'"""
                )
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_sample_state
                       ON records(json_extract(data, '$.project_id'), json_extract(data, '$.state'), id)
                       WHERE kind='wb_voice_local_sample'
                         AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')"""
                )
                db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_spk_active_profiles
                       ON records(json_extract(data, '$.project_id'), id)
                       WHERE kind='wb_voice_local_profile'
                         AND json_extract(data, '$.state') != 'forgotten'"""
                )
                # Pure SQL cascade delete trigger preserves sidecar cleanup even when
                # an older N-1 binary deletes wb_voice_local_meeting directly.
                db.execute(
                    """CREATE TRIGGER IF NOT EXISTS trg_spk_meeting_del_cascade
                       AFTER DELETE ON records WHEN OLD.kind='wb_voice_local_meeting'
                       BEGIN
                         DELETE FROM records WHERE kind='wb_voice_local_undo' AND id=OLD.id;
                         DELETE FROM records WHERE kind='wb_voice_local_live_seg'
                           AND id >= OLD.id || ':' AND id < OLD.id || ';';
                       END"""
                )
                for idx_name in sorted(needed):
                    db.execute(f"ANALYZE {idx_name}")
        except sqlite3.OperationalError as exc:
            if not _is_readonly_sqlite_error(exc):
                _LOG.warning("speaker_local._ensure_indexes failed: %s", exc)
        except Exception as exc:
            _LOG.warning("speaker_local._ensure_indexes failed: %s", exc)

    def _owner_member(self, db, actor: dict) -> dict:
        member = _get(db, "member", actor["id"])
        require(member and member.get("enabled") and member.get("role") == "owner", UNAVAILABLE, 404)
        return member

    def _agent_member(self, db, actor: dict) -> dict:
        member = _get(db, "member", actor["id"])
        require(member and member.get("enabled") and member.get("role") == "agent", UNAVAILABLE, 404)
        return member

    def _project_owner(self, db, project_id: str) -> dict | None:
        owners = [
            row for _, row in _all_by_project(db, "member", project_id)
            if row.get("role") == "owner" and row.get("enabled")
        ]
        return owners[0] if len(owners) == 1 else None

    def _settings_in(self, db) -> dict:
        row = _get(db, SETTINGS_KIND, "default")
        if row:
            return {
                "enabled": bool(row.get("enabled", False)),
                "auto_enable_new_meetings": bool(row.get("auto_enable_new_meetings", False)),
                "live_suggestions_enabled": bool(row.get("live_suggestions_enabled", True)),
                "version": int(row.get("version", 0)),
                "match_auth_generation": int(row.get("match_auth_generation", 1)),
                "global_consent_gen": int(row.get("global_consent_gen", 1)),
            }
        return {
            "enabled": False,
            "auto_enable_new_meetings": False,
            "live_suggestions_enabled": True,
            "version": 0,
            "match_auth_generation": 1,
            "global_consent_gen": 1,
        }

    def _bump_match_auth_generation(self, db) -> dict:
        cur = self._settings_in(db)
        cur["match_auth_generation"] = int(cur.get("match_auth_generation", 1)) + 1
        self.wb.store._put(db, SETTINGS_KIND, "default", cur)
        return cur

    def is_enabled(self) -> bool:
        with self.wb.store.read_transaction() as db:
            return self._settings_in(db)["enabled"]

    def get_settings(self, actor: dict) -> dict:
        with self.wb.store.read_transaction() as db:
            self._owner_member(db, actor)
            return self._settings_in(db)

    def update_settings(self, actor: dict, change: SpeakerLocalSettingsUpdate) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            cur = self._settings_in(db)
            auth_changed = (
                cur["enabled"] != change.enabled
                or cur["live_suggestions_enabled"] != change.live_suggestions_enabled
            )
            updated = {
                "enabled": change.enabled,
                "auto_enable_new_meetings": change.auto_enable_new_meetings if change.enabled else False,
                "live_suggestions_enabled": change.live_suggestions_enabled,
                "version": cur["version"] + 1,
                "match_auth_generation": cur["match_auth_generation"] + (1 if auth_changed else 0),
                "global_consent_gen": cur["global_consent_gen"] + int(cur["enabled"] != change.enabled),
            }
            self.wb.store._put(db, SETTINGS_KIND, "default", updated)

            project_id = owner["project_id"]
            if not change.enabled:
                self._vault_health.pop((project_id, owner["id"]), None)
                # Turning off global switch stops all in-flight analysis/live sessions and cleans up
                # waiting_vault samples via cleanup_pending, while leaving already-active encrypted
                # samples untouched per their retention policy until forgotten/expired.
                for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                    mstate = self._ensure_schema_v3(db, mstate, persist=False)
                    dirty = False
                    job = mstate.get("analysis_job") or {}
                    if job.get("state") in {"queued", "running"}:
                        mstate["analysis_job"] = {"state": "idle"}
                        dirty = True
                    if mstate.get("active_live_session"):
                        self._revoke_session(mstate)
                        dirty = True
                    if mstate.get("group_suggestions"):
                        mstate["group_suggestions"] = {}
                        dirty = True
                    if self._scrub_undo_suggestions_in(db, mstate, None):
                        dirty = True
                    if dirty:
                        mstate["version"] = int(mstate.get("version", 0)) + 1
                        self.wb.store._put(db, MEETING_KIND, mid, mstate)
                for sid, s in _all_by_project(db, SAMPLE_KIND, project_id):
                    if s.get("owner_id") == owner["id"] and s.get("state") == "waiting_vault":
                        self._freeze_sample(db, sid, s)
            elif not change.live_suggestions_enabled:
                for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                    mstate = self._ensure_schema_v3(db, mstate, persist=False)
                    dirty = False
                    if mstate.get("group_suggestions"):
                        mstate["group_suggestions"] = {}
                        dirty = True
                    if self._scrub_undo_suggestions_in(db, mstate, None):
                        dirty = True
                    if dirty:
                        mstate["version"] = int(mstate.get("version", 0)) + 1
                        self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return updated

    def init_new_meeting_in(self, db, meeting: dict, owner_id: str) -> None:
        """Called inside Workbench.create() transaction to apply default-enable setting for new meetings."""
        if meeting.get("mode") == "demo" or meeting.get("input_kind") not in {"live", "audio_file"}:
            return
        settings = self._settings_in(db)
        if not (settings["enabled"] and settings["auto_enable_new_meetings"]):
            return
        owner = self._project_owner(db, meeting["project_id"])
        effective_owner_id = owner["id"] if owner else owner_id
        mstate = self._empty_meeting_state(meeting, effective_owner_id, settings)
        mstate["enabled"] = True
        mstate["match_enabled"] = bool(settings.get("live_suggestions_enabled", True))
        mstate["version"] = 1
        self.wb.store._put(db, MEETING_KIND, meeting["id"], mstate)

    def recover_in(self, db) -> None:
        """Called inside Workbench.recover() on cold process boot to clear interrupted analysis jobs."""
        now = self.now()
        indexes = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name GLOB 'idx_spk_*'"
        )}

        def index_hint(name):
            # Index installation is best-effort. Old writers and restored
            # databases may lack an index, but recovery must still run.
            return f"INDEXED BY {name}" if name in indexes else ""

        candidate_mids: set[str] = {
            row[0]
            for row in db.execute(
                f"""SELECT id FROM records {index_hint("idx_spk_active_mtgs")}
                   WHERE kind='wb_voice_local_meeting'
                     AND (
                         json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                         OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
                     )"""
            )
        }
        candidate_mids.update(
            row[0]
            for row in db.execute(
                f"""SELECT id FROM records {index_hint("idx_spk_legacy_schema")}
                   WHERE kind='wb_voice_local_meeting'
                     AND COALESCE(json_extract(data, '$.schema_version'), 0) < 3"""
            )
        )
        candidate_mids.update(
            row[0] for row in db.execute(
                f"SELECT id FROM records {index_hint('idx_spk_legacy_capture')} WHERE {_LEGACY_CAPTURE_WHERE}"
            )
        )
        overlays_by_mid: dict[str, dict[str, dict]] = {}
        for row_id, raw in db.execute(
            f"SELECT id, data FROM records {index_hint('idx_spk_live_seg')} WHERE kind='wb_voice_local_live_seg'"
        ):
            doc = json.loads(raw)
            sid = doc.get("segment_id")
            info = doc.get("info")
            # The record key is the meeting boundary used by live reads and
            # deletes. A conflicting JSON meeting_id cannot move an overlay.
            omid, separator, _ = row_id.partition(":")
            if omid and separator and sid and isinstance(info, dict):
                overlays_by_mid.setdefault(omid, {})[sid] = info
        candidate_mids.update(overlays_by_mid)
        ordered_mids = sorted(candidate_mids)
        rows: list[tuple[str, str]] = []
        for i in range(0, len(ordered_mids), 500):
            chunk = ordered_mids[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                db.execute(
                    f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                    (MEETING_KIND, *chunk),
                ).fetchall()
            )
        for mid, raw in rows:
            mstate = json.loads(raw)
            mstate = self._ensure_schema_v3(db, mstate, persist=True)
            dirty = False
            overlays = overlays_by_mid.get(mid)
            if overlays:
                segs = mstate.setdefault("segments", {})
                for sid, info in overlays.items():
                    base_info = segs.get(sid)
                    if base_info is None or base_info.get("analysis_gen") is None:
                        segs[sid] = info
                db.execute(
                    "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
                    (LIVE_SEG_KIND, mid + ":", mid + ";"),
                )
                mstate.pop("last_reconciled_watermark", None)
                dirty = True
            job = mstate.get("analysis_job") or {}
            if job.get("state") in {"queued", "running"}:
                mstate["analysis_job"] = {
                    "job_id": job.get("job_id"),
                    "state": "failed",
                    "updated_at": now,
                    "attempt": int(job.get("attempt", 1)),
                    "error": "上次应用退出导致本机发言人分析中断，请点击重新分析。",
                }
                dirty = True
            if mstate.get("active_live_session"):
                self._revoke_session(mstate)
                dirty = True
            if dirty:
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)
        # A process restart destroys every ring. Recheck provisional samples
        # against durable tracks before admitting them to any new session.
        for sid, raw in db.execute("""SELECT id,data FROM records WHERE kind='wb_voice_local_sample'
                AND json_extract(data,'$.state')='active'
                AND json_extract(data,'$.live_capture.session_id') IS NOT NULL""").fetchall():
            sample = json.loads(raw)
            meeting = _get(db, "wb_meeting", sample["meeting_id"])
            if meeting:
                self.recording_closed(db, meeting, *sample["basis"][:2])
            else:
                self._freeze_sample(db, sid, sample)
                self._bump_match_auth_generation(db)
        # Sweep orphan sidecar rows whose parent wb_voice_local_meeting record no longer exists.
        db.execute(
            """DELETE FROM records WHERE kind=?
               AND NOT EXISTS (
                   SELECT 1 FROM records AS m
                   WHERE m.kind=? AND m.id=records.id
               )""",
            (UNDO_KIND, MEETING_KIND),
        )
        db.execute(
            """DELETE FROM records WHERE kind=?
               AND NOT EXISTS (
                   SELECT 1 FROM records AS m
                   WHERE m.kind=?
                     AND m.id=CASE WHEN instr(records.id, ':') > 1
                                   THEN substr(records.id, 1, instr(records.id, ':') - 1)
                                   ELSE json_extract(records.data, '$.meeting_id') END
               )""",
            (LIVE_SEG_KIND, MEETING_KIND),
        )

    def _meeting_with_raw(self, db, project_id: str, mid: str) -> tuple[dict, str]:
        row = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()
        raw = row[0] if row is not None else None
        meeting = json.loads(raw) if raw is not None else None
        require(
            meeting and meeting.get("project_id") == project_id and meeting.get("mode") != "demo",
            "找不到可处理的会议",
            404,
        )
        if meeting.get("state") in {"deleting", "delete_failed"}:
            require(
                False,
                "会议正在删除或删除未完成，请在会议列表重试删除",
                409,
                code="meeting_deletion_fenced",
                deletion_state=meeting["state"],
            )
        require(meeting.get("state") in {"active", "ended"}, "找不到可处理的会议", 404)
        return meeting, raw

    def _meeting(self, db, project_id: str, mid: str) -> dict:
        return self._meeting_with_raw(db, project_id, mid)[0]

    @staticmethod
    def _empty_meeting_state(meeting: dict, owner_id: str, settings: dict) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "project_id": meeting["project_id"],
            "owner_id": owner_id,
            "meeting_id": meeting["id"],
            "enabled": False,
            "match_enabled": bool(settings.get("live_suggestions_enabled", True)),
            "match_gen": 1,
            "consent_gen": 1,
            "version": 0,
            "live_gen": 0,
            "analysis_gen": 0,
            "active_live_session": None,
            "suggestions_stale": False,
            "analysis_job": {"state": "idle"},
            "segments": {},
            "confirmed_segments": {},
            "group_labels": {},
            "segment_overrides": {},
            "group_suggestions": {},
            "rejection_records": [],
            "legacy_review_groups": {},
            "legacy_review_segments": {},
            "history": [],
        }

    @staticmethod
    def _original_windows(db, mid: str) -> dict[str, list | None]:
        """A current transcript alone cannot prove which audio an old annotation described."""
        windows: dict[str, list | None] = {}
        rows = db.execute(
            """SELECT data FROM events WHERE meeting=?
               AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')
               AND json_extract(data, '$.type') IN ('transcript.final', 'transcript.retracted')
               ORDER BY seq""",
            (mid,),
        )
        for (raw,) in rows:
            event = json.loads(raw)
            data = event.get("payload") or {}
            sid = event.get("canonical_segment_id") or data.get("segment_id")
            if not sid:
                continue
            if not event.get("canonical_segment_id") and event.get("source_event_id", "").startswith("audio:"):
                sid = f"{data.get('capture_epoch')}:{data.get('stream_id')}:{sid}"
            basis = _segment_basis(data) if event.get("type") == "transcript.final" else None
            if sid in windows and windows[sid] != basis:
                # The legacy name has no creation revision. Ambiguous windows require review.
                windows[sid] = None
            else:
                windows[sid] = basis
        return windows

    @staticmethod
    def _anchored_groups(mstate: dict) -> set[str]:
        """Only a surviving confirmation of that identity can support its tentative name."""
        anchored = set()
        for sid, name in mstate["confirmed_segments"].items():
            override = mstate["segment_overrides"].get(sid) or {}
            group = override.get("manual_group") or (mstate["segments"].get(sid) or {}).get("group")
            label = mstate["group_labels"].get(group)
            if label and not override.get("cleared") and _same_stored_name(label, name):
                anchored.add(group)
        return anchored

    @staticmethod
    def _prune_groups(mstate: dict) -> None:
        raw = mstate["segments"]
        overrides = mstate["segment_overrides"]
        valid = {info["group"] for info in raw.values() if info.get("group") and info.get("quality") != "overlap"}
        for sid, override in list(overrides.items()):
            if override.get("manual_group") and override["manual_group"] not in valid:
                updated_ov = {k: v for k, v in override.items() if k != "manual_group"}
                if updated_ov.get("cleared") or updated_ov.get("display_name"):
                    overrides[sid] = updated_ov
                else:
                    del overrides[sid]

        # A standalone review never keeps a group prompt alive.
        inherited = set()
        for sid, info in raw.items():
            override = overrides.get(sid) or {}
            group = override.get("manual_group") or info.get("group")
            if (group and info.get("quality") != "overlap" and not override.get("cleared")
                    and not override.get("display_name") and sid not in mstate["confirmed_segments"]
                    and sid not in mstate["legacy_review_segments"] and group not in mstate["group_labels"]):
                inherited.add(group)
        for key in ("group_labels", "group_suggestions", "legacy_review_groups"):
            keep = inherited if key == "legacy_review_groups" else valid
            mstate[key] = {gid: label for gid, label in mstate[key].items() if gid in keep}

    @classmethod
    def _reconcile_segment_basis(cls, mstate: dict, segments: dict[str, dict]) -> set[str]:
        """Run on a transaction-local copy, before projecting labels or inferring new groups."""
        raw = mstate["segments"]
        confirmed = mstate["confirmed_segments"]
        overrides = mstate["segment_overrides"]
        reviews = mstate["legacy_review_segments"]
        changed_groups: set[str] = set()
        for sid in set(raw) | set(confirmed) | set(overrides):
            current = _segment_basis(segments.get(sid))
            info = raw.get(sid) or {}
            override = overrides.get(sid) or {}
            label = confirmed.get(sid) or {}
            revision = (segments.get(sid) or {}).get("acoustic_revision", 0)
            if info and (not current or (info.get("basis") or _segment_basis(info)) != current
                         or info.get("acoustic_revision", 0) != revision):
                raw.pop(sid)
                if info.get("group"):
                    changed_groups.add(info["group"])
            stale_override = override and (not current or override.get("basis") != current
                                            or override.get("acoustic_revision", 0) != revision)
            stale_label = label and (not current or label.get("basis") != current
                                     or label.get("acoustic_revision", 0) != revision)
            if stale_override:
                if override.get("manual_group"):
                    changed_groups.add(override["manual_group"])
                overrides.pop(sid)
            if stale_label:
                confirmed.pop(sid)
            if (stale_override and override.get("display_name")) or stale_label:
                old = override if override.get("display_name") else label
                # Dual-written names represent one decision. Never fall back to its other copy.
                confirmed.pop(sid, None)
                if override.get("display_name"):
                    overrides.pop(sid, None)
                reviews[sid] = {
                    "display_name": old["display_name"], "profile_id": old.get("profile_id"),
                    "reason": "audio_window_changed",
                }
                if info.get("group"):
                    changed_groups.add(info["group"])
        if changed_groups:
            anchored = cls._anchored_groups(mstate)
            for group in changed_groups:
                mstate["group_suggestions"].pop(group, None)
                # Undo restores labels, not the classification that produced this suggestion.
                # The remaining members alone cannot attest the old voice sample.
                for snapshot in mstate.get("history", []):
                    snapshot.get("group_suggestions", {}).pop(group, None)
                if group not in anchored:
                    mstate["group_labels"].pop(group, None)
        cls._prune_groups(mstate)
        return changed_groups

    def _ensure_schema_v3(self, db, mstate: dict, *, persist: bool) -> dict:
        """Upgrade v1 and repair v2 without reconstructing erased sample metadata."""
        version = int(mstate.get("schema_version", 1))
        if version >= SCHEMA_VERSION:
            return mstate

        mid = mstate["meeting_id"]
        project_id = mstate["project_id"]
        owner_id = mstate["owner_id"]
        meeting = _get(db, "wb_meeting", mid) or {"id": mid, "project_id": project_id}
        migrated = {**self._empty_meeting_state(meeting, owner_id, {}), **mstate}
        migrated["schema_version"] = SCHEMA_VERSION
        migrated["history"] = []  # No generation or trustworthy audio snapshots before v3.
        migrated.pop("undo_meta", None)
        segments = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
        originals = self._original_windows(db, mid)
        raw = migrated["segments"]
        overrides = migrated["segment_overrides"]
        confirmed = migrated["confirmed_segments"]
        reviews = migrated["legacy_review_segments"]
        legacy_groups = migrated["legacy_review_groups"]
        if version == 1:
            legacy_groups.update(migrated["group_labels"])
            migrated["group_labels"] = {}
            migrated["group_suggestions"] = {}

        sample_ids = set()
        unlocated_removal = False
        for _, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("owner_id") != owner_id or (sample.get("meeting_id") and sample["meeting_id"] != mid):
                continue
            if sample.get("segment_id") and (
                sample.get("meeting_id") == mid or sample.get("state") in {"removed", "cleanup_pending"}
            ):
                sample_ids.add(sample["segment_id"])
            elif not sample.get("segment_id") and sample.get("state") in {"removed", "cleanup_pending"}:
                unlocated_removal = True

        # Keep legacy rejection spans, even when the original group cannot be restored.
        for gid, pids in (migrated.pop("rejected_suggestions", None) or {}).items():
            members = sorted(sid for sid, info in raw.items()
                             if ((overrides.get(sid) or {}).get("manual_group") or info.get("group")) == gid)
            spans = []
            for sid in members:
                basis = _segment_basis(segments.get(sid))
                if basis:
                    spans.append({"epoch": basis[0], "source": basis[1], "start_ms": basis[2], "end_ms": basis[3]})
            if members:
                for pid in pids or []:
                    migrated["rejection_records"].append({"profile_id": pid, "segment_ids": members, "spans": spans})

        for sid in set(raw) | set(overrides) | set(confirmed):
            info = raw.get(sid) or {}
            override = overrides.get(sid) or {}
            label = confirmed.get(sid) or {}
            current = _segment_basis(segments.get(sid))
            evidence = info.get("basis") or _segment_basis(info) or originals.get(sid)
            if evidence and any(actual is not None and actual != expected for actual, expected in zip(
                (info.get("epoch"), info.get("original_source") or (None if info.get("source") == "merged" else info.get("source")),
                 info.get("audio_start_ms"), info.get("audio_end_ms")), evidence,
            )):
                evidence = None
            if info and evidence:
                info["basis"] = evidence
            # A later classifier may have overwritten raw metadata after a
            # recut. It cannot date a legacy annotation with ambiguous events.
            if sid in originals and originals[sid] != evidence:
                evidence = None
            if override:
                override.setdefault("basis", evidence)
            if label:
                label.setdefault("basis", evidence)
            if override.get("cleared"):
                confirmed.pop(sid, None)
                override.pop("display_name", None)
                override.pop("profile_id", None)
                reviews.pop(sid, None)
                continue
            conflicting = False
            if label.get("display_name") and override.get("display_name") and not _same_stored_name(label, override):
                if (label["display_name"] == override["display_name"]
                        and "profile_id" in label and label["profile_id"] is None):
                    # Old name_segment cleared the confirmation's binding but left the override linked.
                    override.pop("profile_id", None)
                else:
                    conflicting = True
            name = override if override.get("display_name") else label
            if not name.get("display_name"):
                continue
            manual = name.get("provenance") == "manual"
            suspect = conflicting or (not manual and (
                sid in sample_ids or unlocated_removal or (version == 1 and name.get("profile_id"))
            ))
            if suspect or not current or name.get("basis") != current:
                reviews[sid] = {
                    "display_name": name["display_name"], "profile_id": name.get("profile_id"),
                    "reason": "legacy_unverified" if suspect or not name.get("basis") else "audio_window_changed",
                }
                confirmed.pop(sid, None)
                if override.get("manual_group"):
                    overrides[sid] = {"manual_group": override["manual_group"], "basis": override.get("basis")}
                else:
                    overrides.pop(sid, None)
            else:
                # Preserve surviving names and their actual provenance. Do not infer a manual action.
                confirmed[sid] = {
                    "display_name": name["display_name"], "profile_id": name.get("profile_id"), "basis": current,
                }
                if manual:
                    confirmed[sid]["provenance"] = "manual"

        anchored_groups = self._anchored_groups(migrated)
        for gid in list(migrated["group_labels"]):
            if gid not in anchored_groups:
                legacy_groups[gid] = migrated["group_labels"].pop(gid)
        for sid, info in raw.items():
            group = legacy_groups.get(info.get("group"))
            if (group and group.get("display_name") and info.get("basis") != _segment_basis(segments.get(sid))
                    and sid not in confirmed and not (overrides.get(sid) or {}).get("cleared")):
                reviews.setdefault(sid, dict(group))
        self._reconcile_segment_basis(migrated, segments)
        if persist:
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (UNDO_KIND, mid))
            self.wb.store._put(db, MEETING_KIND, mid, migrated)
        return migrated

    @staticmethod
    def _merge_live_overlays_into(db, mstate: dict) -> set[str]:
        mid = mstate.get("meeting_id")
        if not mid or db is None:
            return set()
        overlays = _load_live_seg_overlays(db, mid)
        if not overlays:
            return set()
        segs = mstate.setdefault("segments", {})
        applied: set[str] = set()
        for sid, info in overlays.items():
            base_info = segs.get(sid)
            if base_info is None or base_info.get("analysis_gen") is None:
                segs[sid] = info
                applied.add(sid)
        return applied

    def _save_meeting_state_in(
        self,
        db,
        mid: str,
        mstate: dict,
        overlay_sids: set[str] | None = None,
    ) -> None:
        if not overlay_sids:
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return
        cur_segs = mstate.get("segments") or {}
        removed = [sid for sid in overlay_sids if sid not in cur_segs]
        if removed:
            for sid in removed:
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (LIVE_SEG_KIND, f"{mid}:{sid}"))
        persisted = dict(mstate)
        persisted["segments"] = {k: v for k, v in cur_segs.items() if k not in overlay_sids}
        self.wb.store._put(db, MEETING_KIND, mid, persisted)

    @staticmethod
    def _load_undo_entries(db, mstate: dict) -> list[dict]:
        legacy = mstate.get("history")
        row = _get(db, UNDO_KIND, mstate["meeting_id"]) if db is not None and mstate.get("meeting_id") else None
        stored = list(row.get("entries") or ()) if (row and row.get("project_id") == mstate.get("project_id")) else []
        if legacy:
            return [*legacy, *stored]
        return stored

    def _save_undo_entries(self, db, mstate: dict, entries: list[dict]) -> None:
        trimmed = entries[-MAX_UNDO_HISTORY:] if entries else []
        mstate["history"] = []
        if trimmed:
            mstate["undo_meta"] = {
                "count": len(trimmed),
                "top_gens": _undo_entry_generations(trimmed[-1]),
            }
            self.wb.store._put(db, UNDO_KIND, mstate["meeting_id"], {
                "project_id": mstate["project_id"],
                "owner_id": mstate["owner_id"],
                "meeting_id": mstate["meeting_id"],
                "entries": trimmed,
            })
        else:
            mstate.pop("undo_meta", None)
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (UNDO_KIND, mstate["meeting_id"]))

    @staticmethod
    def _clear_undo_in(db, mstate: dict) -> None:
        mstate["history"] = []
        mstate.pop("undo_meta", None)
        if db is not None and mstate.get("meeting_id"):
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (UNDO_KIND, mstate["meeting_id"]))

    def _scrub_undo_suggestions_in(self, db, mstate: dict, groups_to_scrub: set[str] | None) -> bool:
        if groups_to_scrub is not None and not groups_to_scrub:
            return False
        changed = False
        for snap in mstate.get("history") or ():
            suggs = snap.get("group_suggestions")
            if isinstance(suggs, dict) and suggs:
                if groups_to_scrub is None:
                    suggs.clear()
                    changed = True
                else:
                    for g in groups_to_scrub:
                        if g in suggs:
                            del suggs[g]
                            changed = True
        meta = mstate.get("undo_meta")
        if db is None or not mstate.get("meeting_id"):
            return changed
        if groups_to_scrub is not None and not (meta and meta.get("count")):
            return changed
        row = _get(db, UNDO_KIND, mstate["meeting_id"])
        if not row or row.get("project_id") != mstate.get("project_id"):
            return changed
        entries = row.get("entries") or []
        dirty = False
        for entry in entries:
            if entry.get("format") == "delta_v1":
                put_suggs = (entry.get("put") or {}).get("group_suggestions")
                if isinstance(put_suggs, dict) and put_suggs:
                    if groups_to_scrub is None:
                        put_suggs.clear()
                        dirty = True
                    else:
                        for g in groups_to_scrub:
                            if g in put_suggs:
                                del put_suggs[g]
                                dirty = True
            else:
                suggs = entry.get("group_suggestions")
                if isinstance(suggs, dict) and suggs:
                    if groups_to_scrub is None:
                        suggs.clear()
                        dirty = True
                    else:
                        for g in groups_to_scrub:
                            if g in suggs:
                                del suggs[g]
                                dirty = True
        if dirty:
            self.wb.store._put(db, UNDO_KIND, mstate["meeting_id"], row)
            changed = True
        return changed

    def _meeting_state_in(
        self,
        db,
        meeting: dict,
        owner_id: str,
        settings: dict,
        *,
        persist_migration: bool = True,
        include_live_overlays: bool = True,
        overlay_sids_out: set[str] | None = None,
    ) -> dict:
        row = _get(db, MEETING_KIND, meeting["id"])
        if row and row.get("project_id") == meeting["project_id"]:
            require(row.get("owner_id") == owner_id, UNAVAILABLE, 404)
            state = self._ensure_schema_v3(db, row, persist=persist_migration)
            if include_live_overlays:
                applied = self._merge_live_overlays_into(db, state)
                if overlay_sids_out is not None:
                    overlay_sids_out.update(applied)
            return state
        return self._empty_meeting_state(meeting, owner_id, settings)

    def _is_job_expired(
        self, job: dict, now: float, *, cache_deadlines: list[float] | None = None,
    ) -> tuple[bool, str | None]:
        st = job.get("state")
        if st not in {"queued", "running"}:
            return False, None
        deadline = job.get("queued_expires_at" if st == "queued" else "lease_expires_at")
        if isinstance(deadline, (int, float)):
            if now >= deadline:
                if st == "queued":
                    return True, "本机分人引擎未就绪或未响应，请检查模型状态后重试。"
                return True, "本机发言人分析响应超时，请点击重新分析。"
            if cache_deadlines is not None:
                cache_deadlines.append(deadline)
        return False, None

    def _sweep_stale_analysis_jobs_in(self, db, project_id: str) -> bool:
        now = self.now()
        changed = False
        for mid, mstate in _active_meetings_by_project(db, project_id):
            job = mstate.get("analysis_job") or {}
            expired, msg = self._is_job_expired(job, now)
            if expired:
                mstate = self._ensure_schema_v3(db, mstate, persist=False)
                mstate["analysis_job"] = {
                    "job_id": job.get("job_id"),
                    "state": "failed",
                    "updated_at": now,
                    "attempt": int(job.get("attempt", 1)),
                    "error": msg,
                }
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)
                changed = True
        return changed

    def sweep_stale_jobs_if_needed(self, project_id: str) -> bool:
        """Fast zero-write check before opening a write transaction to sweep expired jobs."""
        now = self.now()
        needs_sweep = False
        with self.wb.store.read_transaction() as db:
            for _, mstate in _active_meetings_by_project(db, project_id):
                expired, _ = self._is_job_expired(mstate.get("analysis_job") or {}, now)
                if expired:
                    needs_sweep = True
                    break
        if not needs_sweep:
            return False
        with self.wb.store.transaction() as db:
            return self._sweep_stale_analysis_jobs_in(db, project_id)

    def _sweep_expired_samples(self, db, project_id: str) -> bool:
        now = self.now()
        rows = db.execute(
            """SELECT id, data FROM records
               WHERE kind='wb_voice_local_sample'
                 AND json_extract(data, '$.project_id')=?
                 AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')
                 AND json_extract(data, '$.state') IN ('waiting_vault', 'active')
                 AND coalesce(json_extract(data, '$.expires_at'), 0) <= ?""",
            (project_id, now),
        ).fetchall()
        if not rows:
            return False
        for sid, raw in rows:
            self._freeze_sample(db, sid, json.loads(raw))
        self._bump_match_auth_generation(db)
        return True

    def _freeze_sample(self, db, sid: str, sample: dict):
        if sample.get("state") in {"cleanup_pending", "removed"}:
            return
        updated = dict(sample)
        updated["version"] = int(sample.get("version", 1)) + 1
        for field in ("choices", "requested_name", "live_capture", "example_anchor", "window_start"):
            updated.pop(field, None)
        updated.pop("segment_text_preview", None)
        updated.pop("audio_path", None)
        updated.pop("output_root", None)
        updated.pop("audio_identity", None)
        updated.pop("basis", None)
        updated.pop("acoustic_revision", None)
        updated.pop("error", None)
        # Transition both active and in-flight waiting_vault samples to cleanup_pending so any
        # concurrent native SpeakerWorker write is deterministically erased (or attested unallocated).
        if sample.get("state") in {"active", "waiting_vault"}:
            updated["state"] = "cleanup_pending"
            updated["physical_version"] = int(sample.get("physical_version", 1))
            updated["last_attempt_at"] = 0.0
            if not updated.get("model_generation"):
                updated["model_generation"] = DEFAULT_MODEL_GENERATION
        else:
            updated["state"] = "removed"
        self.wb.store._put(db, SAMPLE_KIND, sid, updated)
        if updated["state"] == "cleanup_pending":
            self._wake_after_commit(db)

    def has_pending_work(self, db, project_id: str) -> bool:
        if _has_cleanup_pending_sample(db, project_id):
            return True
        now = self.now()
        for _, mstate in _active_meetings_by_project(db, project_id):
            job = mstate.get("analysis_job") or {}
            if job.get("state") in {"queued", "running"}:
                expired, _ = self._is_job_expired(job, now)
                if not expired:
                    return True
        return False

    def delete_meeting(self, db, mid: str, project_id: str):
        """Run inside meeting deletion fence transaction."""
        db.execute(
            "DELETE FROM records WHERE kind IN (?, ?) AND id=? AND json_extract(data,'$.project_id')=?",
            (MEETING_KIND, UNDO_KIND, mid, project_id),
        )
        db.execute(
            "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
            (LIVE_SEG_KIND, mid + ":", mid + ";"),
        )
        froze_any = False
        rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?",
            (SAMPLE_KIND, mid),
        ).fetchall()
        for sid, raw in rows:
            sample = json.loads(raw)
            if sample.get("project_id") == project_id and sample.get("meeting_id") == mid:
                self._freeze_sample(db, sid, sample)
                froze_any = True
        if froze_any:
            self._bump_match_auth_generation(db)

    # MARK: - Audio Track Resolution & Matching Snapshots

    # Track selection is shared with transcript playback for aligned single-epoch archives.
    @staticmethod
    def _saved_tracks(meeting: dict) -> list[dict]:
        tracks = []
        for rec in meeting.get("recordings", ()):
            if rec.get("state") in {"saved", "partial"} and rec.get("path"):
                tracks.append(rec)
        if not tracks and meeting.get("input_kind") == "audio_file":
            imp = meeting.get("audio_import") or {}
            if imp.get("original_path") and imp.get("original_state") in {"saved", "ready", None}:
                tracks.append({
                    "id": (imp.get("import_id") or "import") + ":file",
                    "epoch": imp.get("import_id") or "import",
                    "source": "file",
                    "path": imp["original_path"],
                    "duration_ms": imp.get("duration_ms") or 0,
                })
        if not tracks:
            merged = meeting.get("merged_audio") or {}
            if (
                merged.get("state") == "saved"
                and merged.get("path")
                and int(merged.get("epoch_count") or 0) == 1
                and not bool(merged.get("alignment_warning"))
            ):
                tracks.append({
                    "id": "merged:merged",
                    "epoch": "merged",
                    "source": "merged",
                    "state": "saved",
                    "path": merged["path"],
                    "duration_ms": int(merged.get("duration_ms") or 0),
                })
        return tracks

    def _prepare_import(self, actor, mid, *, enabling=False):
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            meeting = self._meeting(db, owner["project_id"], mid)
            if meeting.get("input_kind") != "audio_file":
                return
            settings = self._settings_in(db)
            state = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=False)
            if settings["enabled"] and (state["enabled"] or enabling):
                self._verify_import(meeting, self.wb.writer_for(meeting).root)

    def _verify_import(self, meeting, root):
        # Only hash old imports on the read path. Writers recheck the file stat.
        original = meeting.get("audio_import") or {}
        digest = original.get("audio_digest")
        if not digest or original.get("verified_speaker_source"):
            return
        for track in self._saved_tracks(meeting):
            if (track.get("source") != "file" or track.get("closed_identity") or track.get("identity")
                    or track.get("epoch") != original.get("import_id")
                    or track.get("path") != original.get("original_path")):
                continue
            expected = self._verified_imports.get((meeting["id"], digest))
            if expected and audio_file_identity(meeting, {**track, "closed_identity": expected}, root):
                return
            verified = audio_file_identity(meeting, track, root, verify_legacy_import=True)
            if verified:
                if len(self._verified_imports) >= 128:
                    self._verified_imports.clear()
                self._verified_imports[(meeting["id"], digest)] = verified
            return

    def _retain_import_receipt(self, db, meeting):
        # Persist only as part of a successful user action, so queued work
        # remains verifiable when a different process claims it.
        changed = False
        original = meeting.get("audio_import") or {}
        digest = original.get("audio_digest")
        verified = self._verified_imports.get((meeting["id"], digest))
        if verified and not original.get("verified_speaker_source"):
            original["verified_speaker_source"] = {"digest": digest, "identity": verified}
            changed = True
        root = Path(self.wb.writer_for(meeting).root)
        for rec in meeting.get("recordings") or ():
            if (
                rec.get("state") not in {"saved", "partial"}
                or not rec.get("path")
                or "identity" in rec
                or "archive_identity" in rec
                or "verified_track_archive" in rec
                or "legacy_verified_identity" in rec
            ):
                continue
            is_legacy_live_m4a = (
                rec.get("source") in {"microphone", "system"}
                and rec.get("state") == "saved"
                and rec.get("archive_state") == "saved"
            )
            is_predigest_import = (
                rec.get("source") == "file"
                and "closed_identity" not in rec
                and "audio_digest" not in original
            )
            if not (is_legacy_live_m4a or is_predigest_import):
                continue
            verified_rec = audio_file_identity(meeting, rec, root, verify_legacy_import=True)
            if verified_rec:
                rec["legacy_verified_identity"] = verified_rec
                changed = True
        if changed:
            self.wb.store._put(db, "wb_meeting", meeting["id"], meeting)

    def _resolve_track_for_segment(self, meeting: dict, seg: dict, tracks: list[dict], output_root: Path) -> dict | None:
        seg_epoch = seg.get("capture_epoch")
        seg_source = seg.get("source")
        chosen = None
        for rec in tracks:
            if rec.get("epoch") == seg_epoch and rec.get("source") == seg_source:
                chosen = rec
                break
        if chosen and seg_source == "file" and not chosen.get("closed_identity"):
            original = meeting.get("audio_import") or {}
            if original.get("original_path") == chosen["path"] and original.get("import_id") == seg_epoch:
                receipt = original.get("verified_speaker_source") or {}
                digest = original.get("audio_digest")
                if receipt.get("digest") == digest:
                    verified = receipt.get("identity")
                else:
                    verified = self._verified_imports.get((meeting["id"], digest))
                if verified:
                    chosen = {**chosen, "closed_identity": verified}
        if chosen and (identity := audio_file_identity(meeting, chosen, output_root)):
            return {**chosen, "identity": identity}
        merged = merged_audio_fallback_track(meeting, seg_epoch, seg_source, output_root)
        if merged and (identity := audio_file_identity(meeting, meeting["merged_audio"], output_root)):
            return {**merged, "identity": identity}
        return None

    @staticmethod
    def _build_cross_source_overlap_index(
        all_segs: list[dict],
    ) -> dict[str, dict[object, tuple[list[int], list[int], list[tuple[int, int]], list[tuple[int, int]], set[object], list[tuple[int, int, object]]]]]:
        raw_by_ep_src: dict[str, dict[object, list[tuple[int, int, object]]]] = {}
        for seg in all_segs:
            ep = seg.get("capture_epoch")
            if not ep:
                continue
            s = seg.get("audio_start_ms")
            e = seg.get("audio_end_ms")
            if type(s) is int and type(e) is int:
                raw_by_ep_src.setdefault(ep, {}).setdefault(seg.get("source"), []).append(
                    (s, e, seg.get("segment_id"))
                )
        index: dict[str, dict[object, tuple[list[int], list[int], list[tuple[int, int]], list[tuple[int, int]], set[object], list[tuple[int, int, object]]]]] = {}
        for ep, src_map in raw_by_ep_src.items():
            ep_entry = {}
            for src, items in src_map.items():
                ivs = [(s, e) for s, e, _ in items]
                starts, ends, degen = _merge_sorted_intervals(ivs)
                raw_valid = sorted((s, e) for s, e in ivs if s < e)
                sids_set = {sid for _, _, sid in items}
                ep_entry[src] = (starts, ends, degen, raw_valid, sids_set, items)
            index[ep] = ep_entry
        return index

    @staticmethod
    def _has_cross_source_overlap_indexed(seg: dict, overlap_index: dict) -> bool:
        s1 = seg.get("audio_start_ms")
        e1 = seg.get("audio_end_ms")
        epoch = seg.get("capture_epoch")
        source = seg.get("source")
        sid = seg.get("segment_id")
        if type(s1) is not int or type(e1) is not int or not epoch or not source:
            return False
        src_map = overlap_index.get(epoch)
        if not src_map:
            return False
        for other_src, (starts, ends, degen, raw_valid, sids_set, items) in src_map.items():
            if other_src == source:
                continue
            if sid in sids_set:
                for s2, e2, other_sid in items:
                    if other_sid != sid and s2 < e1 and s1 < e2:
                        return True
                continue
            if _intervals_overlap(starts, ends, degen, s1, e1, raw_valid):
                return True
        return False

    @staticmethod
    def _has_cross_source_overlap(seg: dict, all_segs: list[dict]) -> bool:
        s1 = seg.get("audio_start_ms")
        e1 = seg.get("audio_end_ms")
        epoch = seg.get("capture_epoch")
        source = seg.get("source")
        sid = seg.get("segment_id")
        if type(s1) is not int or type(e1) is not int or not epoch or not source:
            return False
        for other in all_segs:
            if other.get("segment_id") == sid:
                continue
            if other.get("capture_epoch") != epoch or other.get("source") == source:
                continue
            s2 = other.get("audio_start_ms")
            e2 = other.get("audio_end_ms")
            if type(s2) is int and type(e2) is int and s2 < e1 and s1 < e2:
                return True
        return False

    @classmethod
    def _can_enroll_on_track(
        cls,
        chosen: dict | None,
        info: dict | None,
        seg: dict,
        all_segs: list[dict],
        *,
        overlap_index: dict | None = None,
    ) -> bool:
        if not chosen:
            return False
        if info and (info.get("quality") == "overlap" or info.get("enroll_eligible") is False):
            return False
        if chosen.get("source") == "merged":
            # Merged audio mixes microphone + system. Unless LS-EEND already confirmed non-overlap
            # directly on source=="merged", refuse enrolling windows that overlap another track's segment.
            if not (info and info.get("source") == "merged" and info.get("quality") != "overlap"):
                if overlap_index is not None:
                    if cls._has_cross_source_overlap_indexed(seg, overlap_index):
                        return False
                elif cls._has_cross_source_overlap(seg, all_segs):
                    return False
        return True

    def _pending_enrollment_valid(self, db, sample: dict, settings: dict, owner: dict | None) -> bool:
        """Enrollment approves one window, independently of later name edits or group changes."""
        if sample.get("automatic"):
            return self._voice_current(db, sample, settings, owner)
        if (not owner or not settings["enabled"] or sample.get("owner_id") != owner["id"]
                or sample.get("project_id") != owner["project_id"] or sample.get("expires_at", 0) <= self.now()):
            return False
        mid = sample.get("meeting_id")
        sid = sample.get("segment_id")
        meeting = _get(db, "wb_meeting", mid)
        mstate = _get(db, MEETING_KIND, mid)
        profile = _get(db, PROFILE_KIND, sample.get("profile_id"))
        if (not meeting or meeting.get("state") not in {"active", "ended"} or meeting.get("mode") == "demo"
                or meeting.get("project_id") != owner["project_id"] or not mstate or not mstate.get("enabled")
                or mstate.get("project_id") != owner["project_id"] or mstate.get("owner_id") != owner["id"]
                or mstate.get("consent_gen") != sample.get("consent_gen")
                or settings["global_consent_gen"] != sample.get("global_consent_gen")
                or not profile or profile.get("project_id") != owner["project_id"]
                or profile.get("owner_id") != owner["id"] or profile.get("state") not in {"active", "paused"}):
            return False
        segment = _get(db, "wb_segment", f"{mid}:{sid}")
        basis = _segment_basis(segment)
        if (not basis or basis != sample.get("basis") or segment.get("meeting_id") != mid
                or sample.get("acoustic_revision", 0) != segment.get("acoustic_revision", 0)
                or segment.get("segment_id") != sid or segment.get("type") != "transcript.final"
                or segment.get("retracted") or segment.get("transcript_disputed")
                or sample.get("start_ms") != basis[2] or sample.get("end_ms") != min(basis[3], basis[2] + 10_000)):
            return False
        root = Path(self.wb.writer_for(meeting).root)
        chosen = self._resolve_track_for_segment(meeting, segment, self._saved_tracks(meeting), root)
        if (not chosen or sample.get("output_root") != str(root) or sample.get("audio_path") != chosen["path"]
                or not same_persisted_identity(sample.get("audio_identity"), chosen["identity"])
                or sample.get("source") != chosen["source"]):
            return False
        info = mstate.get("segments", {}).get(sid)
        if info is None or info.get("analysis_gen") is None:
            live_row = _get(db, LIVE_SEG_KIND, f"{mid}:{sid}")
            if live_row and isinstance(live_row.get("info"), dict):
                info = live_row["info"]
        if info and (info.get("basis") != basis or info.get("acoustic_revision", 0) != segment.get("acoustic_revision", 0)):
            info = None
        all_segments = self._meeting_segments(db, meeting) if chosen["source"] == "merged" else []
        return self._can_enroll_on_track(chosen, info, segment, all_segments)

    def _load_active_cohort(
        self,
        db,
        project_id: str,
        owner_id: str,
        *,
        cache_version: int | None = None,
        now: float | None = None,
    ) -> dict:
        if now is None:
            now = self.now()
        # The caller captures the generation before establishing the SQLite
        # snapshot. A concurrent revocation must not label old samples as new.
        data_version = None
        conn_token = None
        cache_key = None
        if cache_version is not None and cache_version == self.wb.store.write_version:
            # SQLite data_version is local to a connection. Two pooled readers
            # can have equal counters on opposite sides of a profile pause.
            conn_token = self._cohort_conn_token(db)
            if conn_token is not None:
                data_version = db.execute("PRAGMA data_version").fetchone()[0]
                cache_key = (conn_token, project_id, owner_id)
                with self._cache_lock:
                    if self._cache_version == cache_version:
                        cached = self._sample_cohort_cache.get(cache_key)
                        if cached is not None and cached[0] == data_version:
                            cohort = cached[1]
                            if cohort["valid_from"] < now < cohort["valid_until"]:
                                return cohort

        profiles_by_id = {
            pid: p
            for pid, p in _active_profiles_by_project(db, project_id)
            if p.get("owner_id") == owner_id
        }
        active_profile_ids = {pid for pid, p in profiles_by_id.items() if p.get("state") == "active"}
        samples = _active_samples_by_project(db, project_id)

        valid_from = float("-inf")
        valid_until = float("inf")
        any_expired_project = False
        has_cleanup_pending = False
        waiting_vault_owner: list[tuple[str, dict]] = []
        registered: dict[str, list[str]] = {}
        active_samples: list[dict] = []

        for sid, sample in samples:
            st = sample.get("state")
            if st in {"waiting_vault", "active"}:
                exp = float(sample.get("expires_at") or 0.0)
                if exp <= now:
                    any_expired_project = True
                    if exp > valid_from:
                        valid_from = exp
                else:
                    if exp < valid_until:
                        valid_until = exp
            if sample.get("owner_id") != owner_id:
                continue
            if st == "active" and sample.get("automatic") and sample["expires_at"] > now:
                registered.setdefault(sample["meeting_id"], []).append(sid)
            if st == "cleanup_pending":
                has_cleanup_pending = True
            elif st == "waiting_vault":
                waiting_vault_owner.append((sid, sample))
            elif (
                st == "active"
                and sample.get("profile_id") in active_profile_ids
                and sample.get("model_generation") == DEFAULT_MODEL_GENERATION
                and sample.get("expires_at", 0) > now
            ):
                active_samples.append({
                    "profile_id": sample["profile_id"],
                    "sample_id": sid,
                    "physical_version": int(sample.get("physical_version", 1)),
                    "model_generation": sample["model_generation"],
                })

        active_samples.sort(key=lambda item: (item["profile_id"], item["sample_id"]))
        by_profile: dict[str, list[list]] = {}
        for item in active_samples:
            by_profile.setdefault(item["profile_id"], []).append([
                item["sample_id"],
                item["physical_version"],
                item["model_generation"],
            ])
        sorted_profiles = sorted([[pid, rows] for pid, rows in by_profile.items()])

        entry = {
            "profiles_by_id": profiles_by_id,
            "active_samples": active_samples,
            "sorted_profiles": sorted_profiles,
            "any_expired_project": any_expired_project,
            "has_cleanup_pending": has_cleanup_pending,
            "waiting_vault_owner": waiting_vault_owner,
            "registered": registered,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "digests": {},
        }
        if cache_version is not None and data_version is not None and cache_key is not None and not any_expired_project:
            need_finalizer = False
            with self._cache_lock:
                if cache_version != self.wb.store.write_version or cache_version < self._cache_version:
                    return entry
                if self._cache_version != cache_version:
                    self._sample_cohort_cache.clear()
                    self._cache_version = cache_version
                if len(self._sample_cohort_cache) >= 32:
                    self._sample_cohort_cache.clear()
                self._sample_cohort_cache[cache_key] = (data_version, entry)
                if conn_token not in self._cohort_conn_tokens:
                    self._cohort_conn_tokens.add(conn_token)
                    need_finalizer = True
            if need_finalizer:
                try:
                    weakref.finalize(db, SpeakerLocalService._evict_cohort_conn, weakref.ref(self), conn_token)
                except TypeError:
                    pass
        return entry

    @staticmethod
    def _digest_from_cohort(
        cohort: dict,
        settings: dict,
        *,
        include_meeting_gen: bool,
        mstate: dict | None = None,
    ) -> tuple[str | None, list[dict]]:
        if not settings.get("enabled"):
            return None, []
        if include_meeting_gen:
            if not settings.get("live_suggestions_enabled", True):
                return None, []
            if mstate is not None and (not mstate.get("enabled") or not mstate.get("match_enabled", True)):
                return None, []
        samples = cohort["active_samples"]
        if not samples:
            return None, []
        auth_gen = int(settings.get("match_auth_generation", 1))
        mtg_gen = (int(mstate.get("match_gen", 1)) if mstate is not None else 0) if include_meeting_gen else None
        dkey = (auth_gen, mtg_gen)
        cached_d = cohort["digests"].get(dkey)
        if cached_d is None:
            if include_meeting_gen:
                payload = {
                    "model_generation": DEFAULT_MODEL_GENERATION,
                    "match_auth_generation": auth_gen,
                    "meeting_match_gen": mtg_gen,
                    "profiles": cohort["sorted_profiles"],
                }
            else:
                payload = {
                    "model_generation": DEFAULT_MODEL_GENERATION,
                    "match_auth_generation": auth_gen,
                    "profiles": cohort["sorted_profiles"],
                }
            cached_d = _sha256_json(payload)[:32]
            cohort["digests"][dkey] = cached_d
        return cached_d, samples

    def _active_samples_wire(self, db, project_id: str, owner_id: str) -> list[dict]:
        return list(self._load_active_cohort(db, project_id, owner_id)["active_samples"])

    def _compute_match_snapshot_digest(
        self,
        db,
        project_id: str,
        owner_id: str,
        settings: dict,
        mstate: dict | None = None,
        *,
        cohort: dict | None = None,
    ) -> tuple[str | None, list[dict]]:
        if not settings.get("enabled") or not settings.get("live_suggestions_enabled", True):
            return None, []
        if mstate is not None and (not mstate.get("enabled") or not mstate.get("match_enabled", True)):
            return None, []
        if cohort is None:
            cohort = self._load_active_cohort(db, project_id, owner_id)
        digest, samples = self._digest_from_cohort(cohort, settings, include_meeting_gen=True, mstate=mstate)
        return digest, list(samples)

    def _compute_vault_cohort_digest(
        self,
        db,
        project_id: str,
        owner_id: str,
        settings: dict,
        *,
        cohort: dict | None = None,
    ) -> tuple[str | None, list[dict]]:
        if not settings.get("enabled"):
            return None, []
        if cohort is None:
            cohort = self._load_active_cohort(db, project_id, owner_id)
        digest, samples = self._digest_from_cohort(cohort, settings, include_meeting_gen=False)
        return digest, list(samples)

    def record_vault_health(self, actor: dict, req: NativeVaultHealthReport) -> dict:
        with self.wb.store.read_transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            project_id = agent["project_id"]
            owner_id = owner["id"]
        self._vault_health[(project_id, owner_id)] = {
            "vault_cohort_digest": req.vault_cohort_digest,
            "status": req.status,
            "unsigned_standard_workspace": bool(req.unsigned_standard_workspace),
            "colliding_profiles": req.colliding_profiles,
        }
        return {"ok": True}

    def vault_health_signature(self, project_id: str, owner_id: str) -> str:
        health = self._vault_health.get((project_id, owner_id))
        return _sha256_json(health)[:12] if health else "none"

    def _resolve_vault_warning(
        self,
        project_id: str,
        owner_id: str,
        settings: dict,
        v_digest: str | None,
        profiles_by_id: dict[str, dict],
        active_sample_pids: set[str],
        *,
        for_meeting: bool,
    ) -> str | None:
        if not settings.get("enabled"):
            return None
        if for_meeting and not settings.get("live_suggestions_enabled", True):
            return None
        if not active_sample_pids:
            return None

        health = self._vault_health.get((project_id, owner_id))
        if v_digest and health and health.get("vault_cohort_digest") == v_digest:
            status = health.get("status")
            if status == "vault_missing":
                return "本机加密声纹库目录缺失（仅存在档案记录），声纹建议已暂停；请在「设置 → 发言人识别」移除失效样本并重新登记。"
            if status == "key_unavailable":
                if health.get("unsigned_standard_workspace"):
                    return "当前为未签名开发测试包，无法读取正式钥匙串声纹库；实时声纹建议已暂停。"
                return "本机钥匙串声纹密钥暂不可读（可能处于锁定或未授权状态），声纹建议已暂停；解锁钥匙串后将自动恢复。"
            if status == "sample_unreadable":
                return "部分已存声纹加密样本缺失或校验未通过，为防止误匹配已暂停声纹建议；请在「设置 → 发言人识别」移除异常样本后重录。"
            if status == "ready":
                raw_pairs = health.get("colliding_profiles") or []
                ranked_pairs: list[tuple[tuple[float, str], tuple[float, str], str, str]] = []
                for pair in raw_pairs:
                    if len(pair) != 2:
                        continue
                    p_a, p_b = profiles_by_id.get(pair[0]), profiles_by_id.get(pair[1])
                    if (
                        not p_a or not p_b
                        or p_a.get("state") != "active" or p_b.get("state") != "active"
                        or pair[0] not in active_sample_pids or pair[1] not in active_sample_pids
                    ):
                        continue
                    k_a = (float(p_a.get("created_at") or 0.0), pair[0])
                    k_b = (float(p_b.get("created_at") or 0.0), pair[1])
                    if k_a <= k_b:
                        ranked_pairs.append((k_a, k_b, p_a["display_name"], p_b["display_name"]))
                    else:
                        ranked_pairs.append((k_b, k_a, p_b["display_name"], p_a["display_name"]))
                if ranked_pairs:
                    ranked_pairs.sort(key=lambda item: (item[0], item[1]))
                    pairs_str = "、".join(f"「{a}」与「{b}」" for _, _, a, b in ranked_pairs[:3])
                    if len(ranked_pairs) > 3:
                        pairs_str += "等"
                    return f"检测到声纹档案{pairs_str}的已存样本高度重合，可能导致实时识别因歧义自动隐去；建议在「设置 → 发言人识别」移除混入他人声音的样本。"

        # Precedence 3: Legacy duplicate active profile names (evaluated even before native health arrives).
        active_ordered = sorted(
            (
                (pid, prof)
                for pid, prof in profiles_by_id.items()
                if prof.get("state") == "active" and pid in active_sample_pids
            ),
            key=lambda kv: (float(kv[1].get("created_at") or 0.0), kv[0]),
        )
        seen_norm: dict[str, str] = {}
        dup_names: list[str] = []
        dup_norms: set[str] = set()
        for _, prof in active_ordered:
            norm = _normalize_profile_name(prof.get("display_name"))
            if not norm:
                continue
            if norm in seen_norm:
                if norm not in dup_norms:
                    dup_norms.add(norm)
                    dup_names.append(seen_norm[norm])
            else:
                seen_norm[norm] = prof["display_name"]
        if dup_names:
            names_str = "、".join(f"「{n}」" for n in dup_names[:3]) + ("等" if len(dup_names) > 3 else "")
            return f"检测到重复同名的有效声纹档案（{names_str}），可能导致实时识别因歧义自动隐去；建议在「设置 → 发言人识别」合并或移除重复档案。"
        return None

    @classmethod
    def _anchored_live_groups(
        cls,
        mstate: dict,
        settings: dict,
        live_gen: int,
        track_prefix: str,
        *,
        db=None,
        undo_entries: list[dict] | None = None,
        live_overlays_loaded: bool = True,
    ) -> set[str]:
        ns_prefix = f"L{live_gen}_{track_prefix}_"
        anchored: set[str] = set()
        named_pids: set[str] = set()
        raw_segs = mstate.get("segments") or {}
        cur_overrides = mstate.get("segment_overrides") or {}
        mid = mstate.get("meeting_id")
        missing_touched_cache: dict[str, dict | None] = {}

        def _seg_info(sid: str) -> dict | None:
            info = raw_segs.get(sid)
            if (info is not None and info.get("analysis_gen") is not None) or live_overlays_loaded or db is None or not mid:
                return info
            if sid not in missing_touched_cache:
                row = _get(db, LIVE_SEG_KIND, f"{mid}:{sid}")
                missing_touched_cache[sid] = row.get("info") if isinstance(row, dict) else None
            return missing_touched_cache[sid] if missing_touched_cache[sid] is not None else info

        def _collect_from_layer(
            g_labels: dict,
            l_groups: dict,
            s_overrides: dict,
            c_segs: dict,
            l_segs: dict,
        ) -> None:
            for gid, lbl in g_labels.items():
                if isinstance(gid, str) and gid.startswith(ns_prefix):
                    anchored.add(gid)
                pid = (lbl or {}).get("profile_id")
                if isinstance(pid, str) and pid:
                    named_pids.add(pid)
            for gid, lbl in l_groups.items():
                if isinstance(gid, str) and gid.startswith(ns_prefix):
                    anchored.add(gid)
                pid = (lbl or {}).get("profile_id")
                if isinstance(pid, str) and pid:
                    named_pids.add(pid)
            for ov in s_overrides.values():
                ov_d = ov or {}
                mg = ov_d.get("manual_group")
                if isinstance(mg, str) and mg.startswith(ns_prefix):
                    anchored.add(mg)
                if not ov_d.get("cleared"):
                    pid = ov_d.get("profile_id")
                    if isinstance(pid, str) and pid:
                        named_pids.add(pid)
            for entry in c_segs.values():
                pid = (entry or {}).get("profile_id")
                if isinstance(pid, str) and pid:
                    named_pids.add(pid)
            for entry in l_segs.values():
                pid = (entry or {}).get("profile_id")
                if isinstance(pid, str) and pid:
                    named_pids.add(pid)
            touched_sids = set(c_segs.keys()) | set(s_overrides.keys()) | set(l_segs.keys())
            for sid in touched_sids:
                # Include BOTH manual_group and underlying segments[sid].group (no `or` short-circuit!)
                # so Undo of manual merge_groups preserves the underlying live group without merging it away.
                mg = (s_overrides.get(sid) or {}).get("manual_group")
                if isinstance(mg, str) and mg.startswith(ns_prefix):
                    anchored.add(mg)
                ug = (_seg_info(sid) or {}).get("group")
                if isinstance(ug, str) and ug.startswith(ns_prefix):
                    anchored.add(ug)

        _collect_from_layer(
            mstate.get("group_labels") or {},
            mstate.get("legacy_review_groups") or {},
            cur_overrides,
            mstate.get("confirmed_segments") or {},
            mstate.get("legacy_review_segments") or {},
        )
        rejection_layers = [mstate.get("rejection_records") or ()]
        if _can_undo(settings, mstate):
            entries = undo_entries if undo_entries is not None else cls._load_undo_entries(db, mstate)
            for snap in entries:
                # Strictly exclude unconfirmed snapshot["group_suggestions"]; only anchor rejection_records
                # when they target an active named profile in this meeting (G5).
                if snap.get("format") == "delta_v1":
                    put = snap.get("put") or {}
                    _collect_from_layer(
                        put.get("group_labels") or {},
                        put.get("legacy_review_groups") or {},
                        put.get("segment_overrides") or {},
                        put.get("confirmed_segments") or {},
                        put.get("legacy_review_segments") or {},
                    )
                    if "rejection_records" in snap:
                        rejection_layers.append(snap.get("rejection_records") or ())
                else:
                    _collect_from_layer(
                        snap.get("group_labels") or {},
                        snap.get("legacy_review_groups") or {},
                        snap.get("segment_overrides") or {},
                        snap.get("confirmed_segments") or {},
                        snap.get("legacy_review_segments") or {},
                    )
                    rejection_layers.append(snap.get("rejection_records") or ())

        if named_pids:
            relevant_recs = [
                rec
                for layer in rejection_layers
                for rec in (layer or ())
                if isinstance(rec, dict) and rec.get("profile_id") in named_pids
            ]
            if relevant_recs:
                rej_sids: set[str] = set()
                rej_span_buckets: dict[tuple, list[tuple[int, int]]] = {}
                for rec in relevant_recs:
                    rej_sids.update(s for s in (rec.get("segment_ids") or ()) if isinstance(s, str))
                    for rs in rec.get("spans") or ():
                        if isinstance(rs, dict):
                            rej_span_buckets.setdefault((rs.get("epoch"), rs.get("source")), []).append(
                                (int(rs.get("start_ms", 0)), int(rs.get("end_ms", 0)))
                            )
                merged_rej_spans = {k: _merge_sorted_intervals(ivs) for k, ivs in rej_span_buckets.items()}
                all_raw_segs = raw_segs
                if not live_overlays_loaded and db is not None and mid:
                    overlays = _load_live_seg_overlays(db, mid)
                    if overlays:
                        merged_segs = dict(raw_segs)
                        for osid, oinfo in overlays.items():
                            base_info = merged_segs.get(osid)
                            if base_info is None or base_info.get("analysis_gen") is None:
                                merged_segs[osid] = oinfo
                        all_raw_segs = merged_segs
                for sid, info in all_raw_segs.items():
                    if not isinstance(info, dict):
                        continue
                    matched = sid in rej_sids
                    if not matched and merged_rej_spans:
                        basis = info.get("basis")
                        if isinstance(basis, list) and len(basis) == 4:
                            ep, src, s_ms, e_ms = basis[0], basis[1], basis[2], basis[3]
                        elif isinstance(info.get("audio_start_ms"), int) and isinstance(info.get("audio_end_ms"), int):
                            ep = info.get("capture_epoch") or info.get("epoch") or ""
                            src = info.get("original_source") or info.get("source") or ""
                            s_ms, e_ms = info["audio_start_ms"], info["audio_end_ms"]
                        else:
                            ep = None
                        if ep is not None:
                            bucket = merged_rej_spans.get((ep, src))
                            if bucket is not None and _intervals_overlap(bucket[0], bucket[1], bucket[2], int(s_ms), int(e_ms)):
                                matched = True
                    if matched:
                        ug = info.get("group")
                        if isinstance(ug, str) and ug.startswith(ns_prefix):
                            anchored.add(ug)
                        mg = (cur_overrides.get(sid) or {}).get("manual_group")
                        if isinstance(mg, str) and mg.startswith(ns_prefix):
                            anchored.add(mg)

        return anchored

    @classmethod
    def _anchored_raw_by_source(
        cls,
        mstate: dict,
        settings: dict,
        live_gen: int,
        *,
        db=None,
        live_overlays_loaded: bool = True,
    ) -> dict[str, list[str]]:
        undo_entries = cls._load_undo_entries(db, mstate) if _can_undo(settings, mstate) else []
        out: dict[str, list[str]] = {}
        for source, track_prefix in (("microphone", "m"), ("system", "s")):
            ns_prefix = f"L{live_gen}_{track_prefix}_"
            anchored = cls._anchored_live_groups(
                mstate, settings, live_gen, track_prefix,
                db=db, undo_entries=undo_entries, live_overlays_loaded=live_overlays_loaded,
            )
            out[source] = sorted(gid[len(ns_prefix):] for gid in anchored if gid.startswith(ns_prefix))
        return out

    def _meeting_segments(self, db, meeting: dict) -> list[dict]:
        """Authoritative multi-epoch ordering matching live/meeting_archive.final_segments."""
        recordings = {r["id"]: r for r in meeting.get("recordings", ())}
        mid = meeting["id"]
        rows = db.execute(
            """SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?
               AND json_extract(data,'$.type')='transcript.final'
               AND NOT coalesce(json_extract(data,'$.retracted'),0)
               AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)""",
            (mid + ":", mid + ";"),
        )
        segs = [json.loads(raw) for (raw,) in rows]
        segs = [s for s in segs if s.get("meeting_id") == mid and s.get("segment_id")]

        def position(s: dict):
            if s.get("source") == "file":
                return (
                    float(s.get("audio_start_ms") or 0) / 1000.0,
                    int(s.get("event_seq") or 0),
                    s.get("segment_id") or "",
                )
            rec = recordings.get(f"{s.get('capture_epoch') or ''}:{s.get('source') or ''}", {})
            base = rec.get("started_at", s.get("received_at", 0))
            return (
                float(base) + float(s.get("audio_start_ms") or 0) / 1000.0,
                int(s.get("event_seq") or 0),
                s.get("segment_id") or "",
            )

        return sorted(segs, key=position)

    @staticmethod
    def _epoch_clock_offsets(meeting: dict, segments: list[dict]) -> dict[str, int]:
        """Reuse meeting_archive.render_transcript cumulative multi-epoch offset math."""
        epoch_order: list[str] = []
        epoch_durations: dict[str, int] = {}
        for rec in meeting.get("recordings", ()):
            if rec.get("source") == "file" or not rec.get("epoch"):
                continue
            ep = rec["epoch"]
            if ep not in epoch_durations:
                epoch_order.append(ep)
                epoch_durations[ep] = 0
            if rec.get("state") != "missing":
                epoch_durations[ep] = max(epoch_durations[ep], logical_track_duration(meeting, rec))
        for s in segments:
            ep = s.get("capture_epoch")
            if not ep or ep == "manual" or s.get("source") == "file":
                continue
            if ep not in epoch_durations:
                epoch_order.append(ep)
                epoch_durations[ep] = 0
        for ep in epoch_order:
            if epoch_durations[ep] <= 0:
                epoch_durations[ep] = max(
                    (
                        int(s.get("audio_end_ms") or s.get("audio_start_ms") or 0)
                        for s in segments
                        if s.get("capture_epoch") == ep and s.get("source") != "file"
                    ),
                    default=0,
                )
        offsets: dict[str, int] = {}
        running_ms = 0
        for ep in epoch_order:
            offsets[ep] = running_ms
            running_ms += epoch_durations[ep]
        return offsets

    @staticmethod
    def _spans_overlap(a: dict, b: dict) -> bool:
        if a.get("epoch") != b.get("epoch") or a.get("source") != b.get("source"):
            return False
        a_s, a_e = int(a.get("start_ms", 0)), int(a.get("end_ms", 0))
        b_s, b_e = int(b.get("start_ms", 0)), int(b.get("end_ms", 0))
        return a_e > b_s and b_e > a_s

    @staticmethod
    def _build_rejection_index(
        mstate: dict,
    ) -> dict[str, tuple[set[str], dict[tuple, tuple[list[int], list[int], list[tuple[int, int]]]]]]:
        records = mstate.get("rejection_records") or ()
        if not records:
            return {}
        raw_by_pid: dict[str, tuple[set[str], dict[tuple, list[tuple[int, int]]]]] = {}
        for rec in records:
            pid = rec.get("profile_id")
            if not pid:
                continue
            entry = raw_by_pid.get(pid)
            if entry is None:
                entry = (set(), {})
                raw_by_pid[pid] = entry
            sid_set, span_buckets = entry
            rec_sids = rec.get("segment_ids")
            if rec_sids:
                sid_set.update(rec_sids)
            for rs in rec.get("spans") or ():
                key = (rs.get("epoch"), rs.get("source"))
                span_buckets.setdefault(key, []).append((int(rs.get("start_ms", 0)), int(rs.get("end_ms", 0))))
        index: dict[str, tuple[set[str], dict[tuple, tuple[list[int], list[int], list[tuple[int, int]]]]]] = {}
        for pid, (sid_set, span_buckets) in raw_by_pid.items():
            merged_map = {key: _merge_sorted_intervals(ivs) for key, ivs in span_buckets.items()}
            index[pid] = (sid_set, merged_map)
        return index

    @staticmethod
    def _is_profile_rejected_for_segment(rejection_index: dict, pid: str, sid: str, seg: dict | None) -> bool:
        entry = rejection_index.get(pid)
        if entry is None:
            return False
        sid_set, span_map = entry
        if sid in sid_set:
            return True
        if not span_map or not seg:
            return False
        s1 = seg.get("audio_start_ms")
        e1 = seg.get("audio_end_ms")
        if not isinstance(s1, int) or not isinstance(e1, int):
            return False
        bucket = span_map.get((seg.get("capture_epoch") or "", seg.get("source") or ""))
        if bucket is None:
            return False
        return _intervals_overlap(bucket[0], bucket[1], bucket[2], s1, e1)

    def _rejected_profiles_for_members(
        self,
        mstate: dict,
        member_sids: list[str],
        segs_by_id: dict[str, dict],
        *,
        rejection_index: dict | None = None,
    ) -> set[str]:
        if not member_sids:
            return set()
        if rejection_index is None:
            records = mstate.get("rejection_records") or ()
            if not records:
                return set()
            rejection_index = self._build_rejection_index(mstate)
        if not rejection_index:
            return set()
        if len(member_sids) == 1:
            sid = member_sids[0]
            seg = segs_by_id.get(sid)
            s1 = seg.get("audio_start_ms") if seg else None
            e1 = seg.get("audio_end_ms") if seg else None
            has_span = isinstance(s1, int) and isinstance(e1, int)
            span_key = ((seg.get("capture_epoch") or ""), (seg.get("source") or "")) if has_span else None
            rejected: set[str] = set()
            for pid, (sid_set, span_map) in rejection_index.items():
                if sid in sid_set:
                    rejected.add(pid)
                    continue
                if has_span and span_map:
                    bucket = span_map.get(span_key)
                    if bucket is not None and _intervals_overlap(bucket[0], bucket[1], bucket[2], s1, e1):
                        rejected.add(pid)
            return rejected

        member_set = set(member_sids)
        member_spans: list[tuple[tuple[str, str], int, int]] = []
        for sid in member_sids:
            seg = segs_by_id.get(sid)
            if seg:
                s1 = seg.get("audio_start_ms")
                e1 = seg.get("audio_end_ms")
                if isinstance(s1, int) and isinstance(e1, int):
                    member_spans.append(((seg.get("capture_epoch") or "", seg.get("source") or ""), s1, e1))
        rejected = set()
        for pid, (sid_set, span_map) in rejection_index.items():
            if sid_set and not member_set.isdisjoint(sid_set):
                rejected.add(pid)
                continue
            if span_map and member_spans:
                for span_key, s1, e1 in member_spans:
                    bucket = span_map.get(span_key)
                    if bucket is not None and _intervals_overlap(bucket[0], bucket[1], bucket[2], s1, e1):
                        rejected.add(pid)
                        break
        return rejected

    # MARK: - Profiles Owner API

    def list_profiles(self, actor: dict) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            self._sweep_expired_samples(db, owner["project_id"])
            profiles = [
                (pid, p) for pid, p in _all_by_project(db, PROFILE_KIND, owner["project_id"])
                if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
            ]
            all_samples = [
                (sid, s) for sid, s in _all_by_project(db, SAMPLE_KIND, owner["project_id"])
                if s.get("owner_id") == owner["id"]
            ]
            by_profile: dict[str, list[tuple[str, dict]]] = {}
            for sid, s in all_samples:
                by_profile.setdefault(s["profile_id"], []).append((sid, s))
            out = []
            for pid, p in sorted(profiles, key=lambda kv: kv[1].get("created_at", 0)):
                p_samples = by_profile.get(pid, [])
                visible_samples = []
                active_cnt = pending_cnt = failed_cnt = cleanup_cnt = 0
                meetings = set()
                expiries = []
                for sid, s in sorted(p_samples, key=lambda kv: kv[1].get("consent_recorded_at", 0), reverse=True):
                    st = s.get("state")
                    if st == "active":
                        active_cnt += 1
                        meetings.add(s.get("meeting_id"))
                        if s.get("expires_at"):
                            expiries.append(s["expires_at"])
                    elif st == "waiting_vault":
                        pending_cnt += 1
                        meetings.add(s.get("meeting_id"))
                    elif st == "failed":
                        failed_cnt += 1
                    elif st == "cleanup_pending":
                        cleanup_cnt += 1
                    if st in {"waiting_vault", "active", "failed", "cleanup_pending"}:
                        visible_samples.append({
                            "sample_id": sid,
                            "meeting_id": s.get("meeting_id"),
                            "meeting_title": s.get("meeting_title") or "未命名会议",
                            "segment_id": s.get("segment_id"),
                            "segment_text_preview": s.get("segment_text_preview") or "",
                            "start_ms": s.get("start_ms", 0),
                            "end_ms": s.get("end_ms", 0),
                            "voiced_ms": s.get("voiced_ms", 0),
                            "state": st,
                            "expires_at": s.get("expires_at", 0),
                            "error": s.get("error"),
                        })
                out.append({
                    "profile_id": pid,
                    "display_name": p["display_name"],
                    "state": p["state"],
                    "version": p["version"],
                    "active_samples": active_cnt,
                    "pending_samples": pending_cnt,
                    "failed_samples": failed_cnt,
                    "cleanup_pending_samples": cleanup_cnt,
                    "source_meeting_count": len([m for m in meetings if m]),
                    "next_expiry": min(expiries) if expiries else None,
                    "samples": visible_samples,
                })
            settings = self._settings_in(db)
            cohort = self._load_active_cohort(db, owner["project_id"], owner["id"])
            v_digest, v_samples = self._compute_vault_cohort_digest(
                db, owner["project_id"], owner["id"], settings, cohort=cohort,
            )
            profiles_by_id = dict(profiles)
            active_sample_pids = {item["profile_id"] for item in v_samples}
            vault_warning = self._resolve_vault_warning(
                owner["project_id"],
                owner["id"],
                settings,
                v_digest,
                profiles_by_id,
                active_sample_pids,
                for_meeting=False,
            )
            return {"profiles": out, "vault_warning": vault_warning}

    def _voice_scopes(self, rows, state, groups, segments, meeting, used):
        """Only manually confirmed members of one named group may share a selection."""
        overlap = self._build_cross_source_overlap_index(list(segments.values()))
        for key, row in rows.items():
            row.pop("voice_scope", None)
            row.pop("voice_example", None)
            basis = _segment_basis(segments[key])
            row["voice_range"] = basis[2:] if basis else None
            row["voice_supported"] = meeting.get("input_kind") == "live" and meeting.get("mode") != "demo"
        for members in groups.values():
            confirmed = {}
            for key in members:
                row = rows[key]
                entry = state["confirmed_segments"].get(key) or {}
                identity = entry.get("profile_id") or entry.get("naming_batch")
                if (identity and entry.get("provenance") == "manual" and row.get("state") == "confirmed"
                        and row.get("display_name") and entry.get("display_name") == row["display_name"]):
                    confirmed.setdefault((row["display_name"], row.get("profile_id"), identity), []).append(key)
            for (name, pid, _), keys in confirmed.items():
                if len(keys) < 2:
                    continue
                token = _sha256_json([(k, rows[k]["segment_state_token"]) for k in sorted(keys)])[:24]
                scope = {"token": token, "count": len(keys), "name": name, "profile_id": pid}
                for key in keys:
                    rows[key]["voice_scope"] = scope

            # One explicit example in the existing consent control, never implicit
            # authorization for a whole anonymous cluster.
            options = []
            for key in members:
                segment = segments[key]
                basis = _segment_basis(segment)
                if (basis and key not in used and basis[3] - basis[2] >= 2500 and rows[key].get("quality") == "speech"
                        and rows[key].get("state") in {"anonymous", "confirmed", "tentative_group"}
                        and segment.get("type") == "transcript.final" and not segment.get("transcript_disputed")
                        and not self._has_cross_source_overlap_indexed(segment, overlap)
                        and not any(a < basis[3] and b > basis[2] for a, b in route_intervals(meeting, *basis[:2]))
                        and not segment.get("retracted") and segment.get("text")):
                    options.append((basis[2], rows[key].get("voiced_ms") or 0, key))
            if not options:
                continue
            candidate = max(options)[2]
            segment = segments[candidate]
            text = segment["text"].strip()[:36]
            example = {
                "token": _sha256_json([candidate, rows[candidate]["segment_state_token"], text])[:24],
                "segment_id": candidate, "text": text,
                "name": rows[candidate].get("display_name"),
                "profile_id": rows[candidate].get("profile_id"),
                "start_ms": segment["audio_start_ms"], "end_ms": segment["audio_end_ms"],
            }
            for key in members:
                basis = _segment_basis(segments[key])
                if (basis and basis[3] - basis[2] < 2500 and "voice_scope" not in rows[key]
                        and rows[key].get("quality") != "overlap"):
                    rows[key]["voice_example"] = example

    def _remember_named_voice(self, db, owner, meeting, settings, state, req, view, segments):
        """Freeze only the explicit naming selection. Never enroll future group members."""
        if meeting.get("input_kind") != "live" or meeting.get("mode") == "demo":
            return "称呼已保存，本次来源不支持自动取样。"
        project = owner["project_id"]
        profiles = dict(_active_profiles_by_project(db, project))
        profile = profiles.get(req.profile_id)
        if not req.profile_id and len(profiles) >= MAX_PROFILES:
            return "称呼已保存，本机声纹档案已满。"
        if req.profile_id:
            if not profile or profile["display_name"] != req.display_name:
                return "称呼已保存，档案称呼不一致，未保存声纹。"
        elif any(p["owner_id"] == owner["id"] and _normalize_profile_name(p["display_name"])
                 == _normalize_profile_name(req.display_name) for p in profiles.values()):
            return "称呼已保存，已有同名档案，请选中已有档案再补样。"

        members = [req.segment_id] if req.segment_id else [
            key for key, row in view["segments"].items() if row.get("group") == req.group_id
        ]
        example = view["segments"].get(req.segment_id, {}).get("voice_example")
        use_example = bool(example and req.voice_scope_token == example["token"])
        if use_example:
            if example["name"] and (example["name"], example["profile_id"]) != (req.display_name, req.profile_id):
                return "称呼已保存，原话归属不同，未登记声纹。"
            members = [example["segment_id"]]
        elif req.voice_scope_token:
            scope = view["segments"].get(req.segment_id, {}).get("voice_scope")
            if (not scope or scope["token"] != req.voice_scope_token or scope["name"] != req.display_name
                    or scope["profile_id"] != req.profile_id):
                return "称呼已保存，取样范围已变化，未登记声纹。"
            members = [key for key, row in view["segments"].items() if row.get("voice_scope") == scope]
        candidates = []
        overlap = self._build_cross_source_overlap_index(list(segments.values()))
        for key in members:
            segment = segments[key]
            entry = state["confirmed_segments"].get(key) or {}
            basis = _segment_basis(segment)
            row = view["segments"][key]
            if not use_example and (entry.get("display_name") != req.display_name
                                    or entry.get("profile_id") != req.profile_id
                                    or entry.get("provenance") != "manual" or entry.get("basis") != basis):
                continue
            if (not basis or row.get("quality") == "overlap" or segment.get("transcript_disputed")
                    or segment.get("retracted") or segment.get("type") != "transcript.final"
                    or self._has_cross_source_overlap_indexed(segment, overlap)):
                continue
            epoch, source, start, end = basis
            if source not in {"microphone", "system"} or end - start < 2500:
                continue
            if any(a < end and b > start for a, b in route_intervals(meeting, epoch, source)):
                continue
            candidates.append((row.get("can_enroll", False), start if meeting["state"] == "active" else 0,
                               row.get("voiced_ms") or 0,
                               min(10000, end - start), start, key))
        if not candidates:
            return "称呼已保存，所选范围暂无合适的单人发言。"
        candidates.sort(reverse=True)
        keys = [item[-1] for item in candidates]
        prior = [s for _, s in _active_samples_by_project(db, project) if s.get("owner_id") == owner["id"]]
        used = {s.get("segment_id") for s in prior if s.get("meeting_id") == meeting["id"]
                and s["state"] in {"waiting_vault", "active"}}
        keys = [key for key in keys if key not in used]
        if not keys:
            return "称呼已保存，所选发言已登记或正在处理。"
        if req.profile_id and sum(s["profile_id"] == req.profile_id for s in prior) >= MAX_SAMPLES_PER_PROFILE:
            return "称呼已保存，该档案已达到样本上限。"
        pid = req.profile_id or secrets.token_hex(16)
        now = self.now()
        sample = {
            "project_id": project, "owner_id": owner["id"], "meeting_id": meeting["id"],
            "profile_id": pid, "profile_version": profile["version"] if profile else None,
            "requested_name": req.display_name, "automatic": True,
            "example_anchor": req.segment_id if use_example else None,
            "meeting_title": meeting.get("title") or "未命名会议",
            "state": "waiting_vault", "version": 1, "physical_version": 1, "voiced_ms": 0,
            "model_generation": None, "consent_recorded_at": now,
            "expires_at": now + req.remember_days * DAY_SECONDS, "error": None,
            **_consent_generations(settings, state),
        }
        sample["choices"] = []
        for key in keys:
            stamp = _audio_stamp(segments[key])
            start, end = stamp["basis"][2:]
            # Try the full prefix, then overlapping middle and tail windows.
            offsets = list(range(start, min(start + 600_000, max(start + 1, end - 9999)), 5000))
            if end - start > 10000 and offsets[-1] != end - 10000:
                offsets.append(end - 10000)
            # Recent audio is more likely to remain in the live ring.
            for offset in (reversed(offsets) if meeting["state"] == "active" else offsets):
                sample["choices"].append({"segment_id": key, "window_start": offset, **stamp})
        self._select_voice_window(sample, meeting, state, settings, segments)
        self.wb.store._put(db, SAMPLE_KIND, secrets.token_hex(16), sample)
        self._wake_after_commit(db)
        return "称呼已保存，录音保存后自动核验。" if sample.get("await_file") else "称呼已保存，正在本机处理声纹。"

    def _select_voice_window(self, sample, meeting, state, settings, segments):
        root = Path(self.wb.writer_for(meeting).root)
        choice = sample["choices"].pop(0)
        sample.update(choice)
        segment = segments[choice["segment_id"]]
        epoch, source, start, end = choice["basis"]
        track = self._resolve_track_for_segment(meeting, segment, self._saved_tracks(meeting), root)
        session = self._valid_session(state, settings, epoch)
        floor = session["authorized_start_frames"].get(source) if session else None
        start = choice["window_start"]
        sample.update(source=source, start_ms=start, end_ms=min(end, start + 10_000),
                      output_root=str(root), segment_text_preview=(segment.get("text") or "")[:80],
                      audio_path=None, audio_identity=None, await_file=True, live_capture=None)
        if track and track["source"] == source:
            self._bind_saved_voice(sample, meeting, track)
        elif floor is not None and start * 16 >= floor and meeting["state"] == "active":
            sample.update(await_file=False, live_capture={
                "session_id": session["session_id"], "meeting_id": meeting["id"],
                "epoch": epoch, "source": source,
            })

    @staticmethod
    def _bind_saved_voice(sample, meeting, track):
        epoch, source = sample["basis"][:2]
        start, end = sample["start_ms"], sample["end_ms"]
        gaps = route_intervals(meeting, epoch, source)
        shift = sum(b - a for a, b in gaps if b <= start)
        if (any(a < end and b > start for a, b in gaps)
                or end - shift > (track.get("duration_ms") or 0)):
            return False
        sample.update(audio_path=track["path"], audio_identity=track["identity"],
                      await_file=False, live_capture=None, file_shift=shift)
        return True

    def recording_closed(self, db, meeting, epoch, source):
        """Verify the current sample only. Older samples in the same profile are independent."""
        for sid, sample in _active_samples_by_project(db, meeting["project_id"]):
            if (not sample.get("automatic") or sample.get("meeting_id") != meeting["id"]
                    or sample["state"] not in {"active", "waiting_vault"}
                    or sample["basis"][:2] != [epoch, source]):
                continue
            segment = _get(db, "wb_segment", meeting["id"] + ":" + sample["segment_id"])
            track = self._resolve_track_for_segment(
                meeting, segment, self._saved_tracks(meeting), Path(self.wb.writer_for(meeting).root),
            ) if segment else None
            if (not track or track["source"] != source
                    or (sample.get("audio_identity") and not same_persisted_identity(
                        sample["audio_identity"], track["identity"]))
                    or not self._bind_saved_voice(sample, meeting, track)):
                self._freeze_sample(db, sid, sample)
                self._bump_match_auth_generation(db)
            else:
                self.wb.store._put(db, SAMPLE_KIND, sid, sample)
                self._wake_after_commit(db)

    @staticmethod
    def _voice_owner_matches(sample, state):
        key = sample["segment_id"]
        anchor = sample.get("example_anchor") or key
        for sid in {key, anchor}:
            entry = state["confirmed_segments"].get(sid)
            if not entry:
                if sid == anchor or sid in state["segment_overrides"]:
                    return False
                continue
            if (entry.get("display_name") != sample["requested_name"]
                    or entry.get("profile_id") not in ({sample["profile_id"]} if sample["profile_version"]
                                                       else {None, sample["profile_id"]})):
                return False
        return True

    def _invalidate_reassigned(self, db, meeting, state):
        changed = False
        for sid, sample in _active_samples_by_project(db, meeting["project_id"]):
            if (sample.get("automatic") and sample["meeting_id"] == meeting["id"]
                    and sample["state"] in {"active", "waiting_vault"}
                    and not self._voice_owner_matches(sample, state)):
                self._freeze_sample(db, sid, sample)
                changed = True
        if changed:
            self._bump_match_auth_generation(db)
        return changed

    def _voice_current(self, db, sample, settings, owner):
        mid = sample["meeting_id"]
        state = _get(db, MEETING_KIND, mid)
        meeting = _get(db, "wb_meeting", mid)
        if (not meeting or not state or not owner or owner["id"] != sample["owner_id"]
                or meeting["project_id"] != owner["project_id"] or state["owner_id"] != owner["id"]
                or not settings["enabled"] or not state["enabled"] or sample["expires_at"] <= self.now()
                or any(sample[k] != v for k, v in _consent_generations(settings, state).items())):
            return False
        key = sample["segment_id"]
        segment = _get(db, "wb_segment", f"{mid}:{key}")
        if (not segment or segment.get("retracted") or segment.get("transcript_disputed")
                or segment["type"] != "transcript.final"
                or any(sample[k] != v for k, v in _audio_stamp(segment).items())
                or not self._voice_owner_matches(sample, state)):
            return False
        profile = _get(db, PROFILE_KIND, sample["profile_id"])
        if sample["profile_version"]:
            if (not profile or profile["state"] not in {"active", "paused"}
                    or profile["version"] != sample["profile_version"] or profile["owner_id"] != owner["id"]
                    or profile["project_id"] != owner["project_id"]):
                return False
        elif profile or any(_normalize_profile_name(p["display_name"]) == _normalize_profile_name(sample["requested_name"])
                            for _, p in _active_profiles_by_project(db, owner["project_id"]) if p["owner_id"] == owner["id"]):
            return False
        epoch, source, start, end = sample["basis"]
        if any(a < end and b > start for a, b in route_intervals(meeting, epoch, source)):
            return False
        if self._has_cross_source_overlap(segment, self._meeting_segments(db, meeting)):
            return False
        if sample.get("live_capture"):
            session = self._valid_session(state, settings, epoch)
            return bool(session and session["session_id"] == sample["live_capture"]["session_id"]
                        and session["authorized_start_frames"].get(source, start * 16 + 1) <= start * 16)
        if sample.get("await_file"):
            record = next((r for r in meeting.get("recordings", [])
                           if r["epoch"] == epoch and r["source"] == source), None)
            if not record or record["state"] not in {"recording", "copying"}:
                return False
            return meeting["state"] == "active" or self.now() < (meeting.get("ended_at") or sample["consent_recorded_at"]) + DAY_SECONDS
        root = Path(self.wb.writer_for(meeting).root)
        track = self._resolve_track_for_segment(meeting, segment, self._saved_tracks(meeting), root)
        return bool(track and track["source"] == source and track["path"] == sample["audio_path"]
                    and same_persisted_identity(sample["audio_identity"], track["identity"]))

    @staticmethod
    def _enrollment_wire(sid, sample):
        shift = sample.get("file_shift", 0)
        item = {
            "sample_id": sid, "profile_id": sample["profile_id"], "sample_version": sample["version"],
            "output_root": sample["output_root"], "audio_path": sample["audio_path"],
            "audio_identity": sample["audio_identity"], "start_ms": sample["start_ms"] - shift,
            "end_ms": sample["end_ms"] - shift,
        }
        if sample.get("automatic"):
            item["bounded"] = True
            if sample.get("live_capture"):
                item["live_capture"] = sample["live_capture"]
        return item

    def enroll_profile(self, actor: dict, req: ProfileEnrollRequest) -> dict:
        """Pure voiceprint enrollment: creates/updates profile and queues waiting_vault sample ONLY.
        Zero implicit mutation of current meeting group_labels or segment_overrides (F03 / R03).
        """
        self._prepare_import(actor, req.meeting_id)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            project_id = owner["project_id"]
            self._sweep_expired_samples(db, project_id)
            settings = self._settings_in(db)
            require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            meeting = self._meeting(db, project_id, req.meeting_id)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            _require_enabled(settings, mstate)
            all_segs = self._meeting_segments(db, meeting)
            selected_tracks = {}
            view = self._project_meeting_view(
                db, owner, meeting, settings, mstate=mstate, all_segs=all_segs, selected_tracks=selected_tracks,
            )
            row = view["segments"].get(req.segment_id) or {}
            _require_token(row.get("segment_state_token"), req.expected_segment_token)
            if req.group_id:
                _require_token(row.get("group_state_token") if row.get("group") == req.group_id else None,
                               req.expected_group_token)
            require(row.get("can_enroll"), "请选择至少 2.5 秒、有本机录音的清晰单人发言", 409)
            self._retain_import_receipt(db, meeting)
            seg = next(s for s in all_segs if s["segment_id"] == req.segment_id)
            track = selected_tracks[(seg["capture_epoch"], seg["source"])]
            start_ms = seg["audio_start_ms"]
            end_ms = min(seg["audio_end_ms"], start_ms + 10_000)
            now = self.now()

            existing_samples = [
                s for _, s in _all_by_project(db, SAMPLE_KIND, project_id)
                if s.get("owner_id") == owner["id"]
            ]

            if req.profile_id:
                pid = req.profile_id
                profile = _get(db, PROFILE_KIND, pid)
                require(
                    profile
                    and profile.get("project_id") == project_id
                    and profile.get("owner_id") == owner["id"]
                    and profile.get("state") in {"active", "paused"},
                    "找不到目标声纹档案",
                    404,
                )
                # Registering another sample does not grant permission to rename the profile.
                require(not req.display_name or req.display_name == profile["display_name"],
                        "档案称呼已变化，请重新核对后登记", 409, code="speaker_state_conflict")
            else:
                active_profiles_with_ids = [
                    (cand_pid, p) for cand_pid, p in _all_by_project(db, PROFILE_KIND, project_id)
                    if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
                ]
                norm_req = _normalize_profile_name(req.display_name)
                same_name_matches = [
                    (cand_pid, p) for cand_pid, p in active_profiles_with_ids
                    if _normalize_profile_name(p.get("display_name")) == norm_req
                ]
                reusable_shell: tuple[str, dict] | None = None
                for cand_pid, p in sorted(same_name_matches, key=lambda kv: (float(kv[1].get("created_at") or 0.0), kv[0])):
                    live_cnt = sum(
                        1 for s in existing_samples
                        if s.get("profile_id") == cand_pid and s.get("state") in {"waiting_vault", "active"}
                    )
                    if p.get("state") == "paused" or live_cnt > 0:
                        require(
                            False,
                            f"已存在同名声纹档案「{p['display_name']}」，请选择「补充到已有档案」或使用区分称呼",
                            409,
                            code="speaker_duplicate_profile_name",
                        )
                    if reusable_shell is None and p.get("state") == "active":
                        reusable_shell = (cand_pid, p)

                if reusable_shell is not None:
                    pid, shell_prof = reusable_shell
                    profile = dict(shell_prof)
                    profile["display_name"] = req.display_name
                    profile["version"] = int(profile.get("version", 1)) + 1
                    profile["updated_at"] = now
                else:
                    require(
                        len(active_profiles_with_ids) < MAX_PROFILES,
                        f"本机声纹档案最多支持 {MAX_PROFILES} 位发言人",
                        409,
                    )
                    pid = secrets.token_hex(16)
                    profile = {
                        "project_id": project_id,
                        "owner_id": owner["id"],
                        "display_name": req.display_name,
                        "state": "active",
                        "version": 1,
                        "created_at": now,
                        "updated_at": now,
                    }
            profile_live = [
                s for s in existing_samples
                if s.get("profile_id") == pid and s.get("state") in {"waiting_vault", "active"}
            ]
            require(
                len(profile_live) < MAX_SAMPLES_PER_PROFILE,
                f"同一发言人最多保存 {MAX_SAMPLES_PER_PROFILE} 条声纹样本，请先移除旧样本",
                409,
            )
            dup = any(
                s.get("meeting_id") == req.meeting_id
                and s.get("segment_id") == req.segment_id
                and s.get("state") in {"waiting_vault", "active"}
                for s in existing_samples
            )
            require(not dup, "这条发言已登记过声纹样本", 409)

            if not req.profile_id:
                self.wb.store._put(db, PROFILE_KIND, pid, profile)
            sid = secrets.token_hex(16)
            preview = (seg.get("text") or "").strip()[:80]
            sample = {
                "project_id": project_id,
                "owner_id": owner["id"],
                "profile_id": pid,
                "meeting_id": req.meeting_id,
                "meeting_title": meeting.get("title") or "未命名会议",
                "segment_id": req.segment_id,
                "segment_text_preview": preview,
                "output_root": str(self.wb.writer_for(meeting).root),
                "audio_path": track["path"],
                "audio_identity": track["identity"],
                "source": track["source"],
                **_audio_stamp(seg),
                **_consent_generations(settings, mstate),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "voiced_ms": 0,
                "state": "waiting_vault",
                "version": 1,
                "physical_version": 1,
                "model_generation": None,
                "consent_recorded_at": now,
                "expires_at": now + req.expiry_days * DAY_SECONDS,
                "error": None,
            }
            self.wb.store._put(db, SAMPLE_KIND, sid, sample)
            self._wake_after_commit(db)

            return {
                "profile_id": pid,
                "display_name": profile["display_name"],
                "sample_id": sid,
                "state": "waiting_vault",
            }

    def update_profile(self, actor: dict, pid: str, req: ProfileUpdateRequest) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            profile = _get(db, PROFILE_KIND, pid)
            require(
                profile
                and profile.get("project_id") == owner["project_id"]
                and profile.get("owner_id") == owner["id"]
                and profile.get("state") != "forgotten",
                "找不到该声纹档案",
                404,
            )
            now = self.now()
            bump_auth = False
            if req.action == "rename":
                norm_target = _normalize_profile_name(req.display_name)
                for other_pid, other_p in _all_by_project(db, PROFILE_KIND, owner["project_id"]):
                    if (
                        other_pid != pid
                        and other_p.get("owner_id") == owner["id"]
                        and other_p.get("state") != "forgotten"
                        and _normalize_profile_name(other_p.get("display_name")) == norm_target
                    ):
                        require(
                            False,
                            f"已存在同名声纹档案「{other_p['display_name']}」，请使用区分称呼",
                            409,
                            code="speaker_duplicate_profile_name",
                        )
                profile["display_name"] = req.display_name
            elif req.action == "pause":
                if profile["state"] != "paused":
                    bump_auth = True
                profile["state"] = "paused"
            elif req.action == "resume":
                if profile["state"] != "active":
                    bump_auth = True
                profile["state"] = "active"
            elif req.action == "forget":
                bump_auth = True
                profile["state"] = "forgotten"
                for sid, s in _all_by_project(db, SAMPLE_KIND, owner["project_id"]):
                    if s.get("profile_id") == pid:
                        self._freeze_sample(db, sid, s)
            profile["version"] = int(profile.get("version", 1)) + 1
            profile["updated_at"] = now
            self.wb.store._put(db, PROFILE_KIND, pid, profile)
            if bump_auth:
                self._bump_match_auth_generation(db)
            return {
                "profile_id": pid,
                "display_name": profile["display_name"],
                "state": profile["state"],
                "version": profile["version"],
            }

    def remove_sample(self, actor: dict, pid: str, sid: str) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            sample = _get(db, SAMPLE_KIND, sid)
            require(
                sample
                and sample.get("project_id") == owner["project_id"]
                and sample.get("owner_id") == owner["id"]
                and sample.get("profile_id") == pid,
                "找不到该声纹样本",
                404,
            )
            self._freeze_sample(db, sid, sample)
            self._bump_match_auth_generation(db)
            fresh = _get(db, SAMPLE_KIND, sid)
            return {"sample_id": sid, "state": fresh["state"]}

    # MARK: - Meeting Speaker View & Controls (Owner API)

    @staticmethod
    def _analysis_scope(meeting, mstate, settings, segments, *, audio_stamps: dict[str, dict] | None = None):
        # Whole-track inference also reads the gaps between transcript windows.
        grants = mstate.get("capture_grants") or {}
        sources = set()
        evidence = []
        for track in meeting.get("recordings", []):
            if track.get("state") not in {"saved", "partial"}:
                continue
            sources.add((track.get("epoch"), track.get("source")))
            evidence.append([track.get(k) for k in (
                "id", "path", "duration_ms", "closed_identity", "archive_identity", "identity", "unverified_source"
            )])
        merged = meeting.get("merged_audio") or {}
        if merged.get("state") == "saved":
            for source_id in merged.get("source_ids", []):
                epoch, _, source = source_id.rpartition(":")
                sources.add((epoch, source))
            evidence.append([merged.get("identity"), merged.get("source_ids"), merged.get("duration_ms")])
        if audio_stamps is not None:
            windows = audio_stamps
        else:
            windows = {}
            for s in segments:
                basis = _segment_basis(s)
                if basis:
                    windows[s["segment_id"]] = {"basis": basis, "acoustic_revision": s.get("acoustic_revision", 0)}
        sources.update((row["basis"][0], row["basis"][1]) for row in windows.values())
        history_required = any(
            not grants.get(ep, {}).get("full") or src not in grants[ep].get("sources", [])
            for ep, src in sources
        )
        token = _sha256_json({
            "meeting": meeting["id"], "consent": _consent_generations(settings, mstate),
            "grants": grants, "audio": evidence, "windows": windows,
            "generation": mstate.get("analysis_gen", 0),
            "request": mstate.get("history_grant_gen", 0),
        })
        return history_required, token

    @staticmethod
    def _resolve_profile_name(entry: dict | None, profiles_by_id: dict[str, dict]) -> tuple[str | None, str | None, int]:
        if not entry or not entry.get("display_name"):
            return None, None, 0
        pid = entry.get("profile_id") or ""
        prof = profiles_by_id.get(pid)
        if prof:
            return prof["display_name"], pid, int(prof.get("version", 1))
        return entry["display_name"], None, 0

    def _build_segment_view_entry(
        self,
        *,
        meeting_id: str,
        sid: str,
        seg: dict,
        audio_stamp: dict,
        auth_gens: dict,
        track_token: list | None,
        can_enroll: bool,
        info: dict | None,
        override: dict,
        conf: dict | None,
        leg_seg: dict | None,
        group_index: dict[str, int],
        group_labels: dict,
        legacy_groups: dict,
        valid_sugg_by_group: dict[str, dict],
        profiles_by_id: dict[str, dict],
        rejection_index: dict,
        include_tokens: bool = True,
    ) -> tuple[dict, str | None, str]:
        """Compute one projected segment row, its effective group id, and its counter category."""
        quality = (info or {}).get("quality", "unresolved")
        gid = override.get("manual_group") or (info or {}).get("group")
        voiced_ms = int((info or {}).get("voiced_ms", 0))
        counter_kind = ""

        if override.get("cleared"):
            entry = {
                "quality": quality,
                "group": gid,
                "group_number": group_index.get(gid) if gid else None,
                "state": "anonymous" if gid else "unresolved",
                "voiced_ms": voiced_ms,
                "can_enroll": can_enroll,
            }
        elif override.get("display_name"):
            name, pid, _ = self._resolve_profile_name(override, profiles_by_id)
            entry = {
                "quality": quality,
                "group": gid,
                "group_number": group_index.get(gid) if gid else None,
                "state": "confirmed",
                "display_name": name,
                "profile_id": pid,
                "voiced_ms": voiced_ms,
                "can_enroll": can_enroll,
            }
            if gid:
                counter_kind = "confirmed"
        elif conf and conf.get("display_name"):
            name, pid, _ = self._resolve_profile_name(conf, profiles_by_id)
            entry = {
                "quality": quality,
                "group": gid,
                "group_number": group_index.get(gid) if gid else None,
                "state": "confirmed",
                "display_name": name,
                "profile_id": pid,
                "voiced_ms": voiced_ms,
                "can_enroll": can_enroll,
            }
            if gid:
                counter_kind = "confirmed"
        elif quality == "overlap":
            entry = {
                "quality": "overlap",
                "group": None,
                "group_number": None,
                "state": "overlap",
                "voiced_ms": voiced_ms,
                "can_enroll": False,
            }
        elif leg_seg and leg_seg.get("display_name"):
            name, pid, _ = self._resolve_profile_name(leg_seg, profiles_by_id)
            entry = {
                "quality": quality,
                "group": gid,
                "group_number": group_index.get(gid) if gid else None,
                "state": "legacy_review",
                "legacy_review_scope": "segment",
                "legacy_review_name": name,
                "legacy_review_profile_id": pid,
                "voiced_ms": voiced_ms,
                "can_enroll": can_enroll,
            }
            if gid in legacy_groups and _same_stored_name(leg_seg, legacy_groups[gid]):
                counter_kind = "legacy"
        elif gid:
            glbl = group_labels.get(gid)
            lgrp = legacy_groups.get(gid)
            vsugg = valid_sugg_by_group.get(gid)
            if glbl and glbl.get("display_name"):
                name, pid, _ = self._resolve_profile_name(glbl, profiles_by_id)
                if pid and self._is_profile_rejected_for_segment(rejection_index, pid, sid, seg):
                    entry = {
                        "quality": quality,
                        "group": gid,
                        "group_number": group_index.get(gid),
                        "state": "anonymous",
                        "voiced_ms": voiced_ms,
                        "can_enroll": can_enroll,
                    }
                else:
                    entry = {
                        "quality": quality,
                        "group": gid,
                        "group_number": group_index.get(gid),
                        "state": "tentative_group",
                        "tentative_display_name": name,
                        "tentative_profile_id": pid,
                        "voiced_ms": voiced_ms,
                        "can_enroll": can_enroll,
                    }
                    counter_kind = "tentative"
            elif lgrp and lgrp.get("display_name"):
                name, pid, _ = self._resolve_profile_name(lgrp, profiles_by_id)
                entry = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid),
                    "state": "legacy_review",
                    "legacy_review_scope": "group",
                    "legacy_review_name": name,
                    "legacy_review_profile_id": pid,
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
                counter_kind = "legacy"
            elif vsugg:
                entry = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid),
                    "state": "suggested",
                    "suggested_profile_id": vsugg["profile_id"],
                    "suggested_name": vsugg["suggested_name"],
                    "confidence_band": vsugg["confidence_band"],
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
            else:
                entry = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid),
                    "state": "anonymous",
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
        else:
            entry = {
                "quality": quality,
                "group": None,
                "group_number": None,
                "state": "unresolved",
                "voiced_ms": voiced_ms,
                "can_enroll": can_enroll,
            }

        if include_tokens:
            entry["segment_state_token"] = _sha256_json({
                "mid": meeting_id,
                "sid": sid,
                **audio_stamp,
                "track": track_token,
                "authorization": auth_gens,
                "effective": {key: value for key, value in entry.items() if key != "group_number"},
                "cleared": bool(override.get("cleared")),
                "manual_group": override.get("manual_group"),
                "legacy_identity": [leg_seg.get("display_name"), leg_seg.get("profile_id")] if leg_seg else None,
            })[:24]
        return entry, gid, counter_kind

    def _build_group_summary_entry(
        self,
        *,
        meeting_id: str,
        gid: str,
        idx: int,
        members: list[str],
        seg_view: dict[str, dict],
        auth_gens: dict,
        glbl: dict | None,
        lgrp: dict | None,
        vsugg: dict | None,
        c_cnt: int,
        t_cnt: int,
        l_cnt: int,
        profiles_by_id: dict[str, dict],
        current_digest: str | None,
    ) -> dict:
        member_fingerprints = [[sid, seg_view[sid]["segment_state_token"]] for sid in sorted(members)]
        label_name, label_pid, label_pver = self._resolve_profile_name(glbl, profiles_by_id)
        leg_name, leg_pid, leg_pver = self._resolve_profile_name(lgrp, profiles_by_id)

        group_state_token = _sha256_json({
            "mid": meeting_id,
            "gid": gid,
            "authorization": auth_gens,
            "members": member_fingerprints,
            "label": [label_name, label_pid, label_pver, bool(glbl and glbl.get("confirmed"))],
            "legacy": [leg_name, leg_pid, leg_pver, (lgrp or {}).get("profile_id")],
            "sugg": [
                vsugg["profile_id"],
                vsugg["profile_version"],
                vsugg["suggested_name"],
                current_digest,
            ] if vsugg else None,
        })[:24]

        if glbl and label_name:
            fully_confirmed = c_cnt > 0 and t_cnt == 0 and c_cnt == len(members)
            g_entry = {
                "group_id": gid,
                "group_number": idx,
                "label_display": label_name,
                "has_group_label": True,
                "confirmed": fully_confirmed,
                "profile_id": label_pid,
                "segment_count": len(members),
                "confirmed_count": c_cnt,
                "tentative_count": t_cnt,
                "legacy_review_count": l_cnt,
                "group_state_token": group_state_token,
            }
        elif lgrp and leg_name:
            g_entry = {
                "group_id": gid,
                "group_number": idx,
                "label_display": f"声音 {idx}",
                "has_group_label": False,
                "confirmed": False,
                "legacy_review_name": leg_name,
                "legacy_review_profile_id": leg_pid,
                "segment_count": len(members),
                "confirmed_count": c_cnt,
                "tentative_count": t_cnt,
                "legacy_review_count": l_cnt,
                "group_state_token": group_state_token,
            }
        elif vsugg:
            g_entry = {
                "group_id": gid,
                "group_number": idx,
                "label_display": f"声音 {idx}",
                "has_group_label": False,
                "confirmed": False,
                "suggested_profile_id": vsugg["profile_id"],
                "suggested_name": vsugg["suggested_name"],
                "confidence_band": vsugg["confidence_band"],
                "segment_count": len(members),
                "confirmed_count": c_cnt,
                "tentative_count": t_cnt,
                "legacy_review_count": l_cnt,
                "group_state_token": group_state_token,
            }
        else:
            g_entry = {
                "group_id": gid,
                "group_number": idx,
                "label_display": f"声音 {idx}",
                "has_group_label": False,
                "confirmed": False,
                "segment_count": len(members),
                "confirmed_count": c_cnt,
                "tentative_count": t_cnt,
                "legacy_review_count": l_cnt,
                "group_state_token": group_state_token,
            }
        for sid in members:
            if sid in seg_view:
                seg_view[sid]["group_state_token"] = group_state_token
        return g_entry

    def _project_meeting_view(
        self,
        db,
        owner: dict,
        meeting: dict,
        settings: dict,
        *,
        persist_migration: bool = False,
        mstate: dict | None = None,
        all_segs: list[dict] | None = None,
        selected_tracks: dict | None = None,
        cache_version: int | None = None,
        cache_deadlines: list[float] | None = None,
        cache_meta: dict | None = None,
        out_ctx: dict | None = None,
        cohort: dict | None = None,
        now: float | None = None,
        include_tokens: bool = True,
    ) -> dict:
        if mstate is None:
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=persist_migration)
        if all_segs is None:
            all_segs = self._meeting_segments(db, meeting)
        if selected_tracks is None:
            selected_tracks = {}
        segs_by_id: dict[str, dict] = {}
        audio_stamps: dict[str, dict] = {}
        for s in all_segs:
            basis = _segment_basis(s)
            if basis:
                sid = s["segment_id"]
                segs_by_id[sid] = s
                audio_stamps[sid] = {"basis": basis, "acoustic_revision": s.get("acoustic_revision", 0)}
        self._reconcile_segment_basis(mstate, segs_by_id)
        enabled = settings["enabled"] and mstate["enabled"]
        if now is None:
            now = self.now()
        if cohort is None:
            cohort = self._load_active_cohort(db, owner["project_id"], owner["id"], cache_version=cache_version, now=now)
        profiles_by_id = cohort["profiles_by_id"]
        current_digest, active_samples = self._digest_from_cohort(
            cohort, settings, include_meeting_gen=True, mstate=mstate,
        )
        eligible_profile_ids = {s["profile_id"] for s in active_samples}

        tracks = self._saved_tracks(meeting) if include_tokens else []
        output_root = Path(self.wb.writer_for(meeting).root) if include_tokens else None
        can_analyze = enabled and bool(tracks) and 0 < len(segs_by_id) <= MAX_ANALYZE_SEGMENTS

        # Project expired job state cleanly even in read transactions.
        job_view = dict(mstate.get("analysis_job") or {"state": "idle"})
        if cache_meta is not None and cache_deadlines is None:
            cache_deadlines = []
        expired, exp_msg = self._is_job_expired(job_view, now, cache_deadlines=cache_deadlines)
        if cache_deadlines is not None:
            cache_deadlines.append(cohort["valid_until"])
        if cache_meta is not None:
            # Keep cache metadata separate from the private label/track context.
            # A clock rollback must never reuse an expired sample or job view.
            cache_meta.update(
                valid_from=now, min_next_expiry_ts=min(cache_deadlines),
                meeting_version=int(mstate.get("version", 0)), now=now,
                job_expired=expired,
            )
        if expired:
            job_view = {
                "job_id": job_view.get("job_id"),
                "state": "failed",
                "updated_at": now,
                "attempt": int(job_view.get("attempt", 1)),
                "error": exp_msg,
            }
        public_job = {
            "state": job_view.get("state", "idle"),
            "job_id": job_view.get("job_id"),
            "updated_at": job_view.get("updated_at"),
            "error": job_view.get("error"),
        }

        raw_segs = mstate.get("segments") or {}
        confirmed_segs = mstate.get("confirmed_segments") or {}
        group_labels = mstate.get("group_labels") or {}
        seg_overrides = mstate.get("segment_overrides") or {}
        group_suggestions = mstate.get("group_suggestions") or {}
        legacy_groups = mstate.get("legacy_review_groups") or {}
        legacy_segs = mstate.get("legacy_review_segments") or {}

        first_seen: dict[str, int] = {}
        group_members: dict[str, list[str]] = {}
        for idx_seg, sid in enumerate(segs_by_id):
            info = raw_segs.get(sid)
            override = seg_overrides.get(sid) or {}
            gid = override.get("manual_group") or (info.get("group") if info else None)
            if gid:
                if gid not in group_members:
                    first_seen[gid] = idx_seg
                    group_members[gid] = []
                group_members[gid].append(sid)

        group_order = sorted(
            group_members.keys(),
            key=lambda gid: (-len(group_members[gid]), first_seen[gid]),
        )
        group_index = {gid: idx + 1 for idx, gid in enumerate(group_order)}

        rejection_index = self._build_rejection_index(mstate)
        valid_sugg_by_group: dict[str, dict] = {}
        for gid in group_order:
            sugg = group_suggestions.get(gid)
            if not sugg or not current_digest:
                continue
            pid = sugg.get("profile_id")
            if (
                pid in eligible_profile_ids
                and sugg.get("match_snapshot_digest") == current_digest
            ):
                rej_pids = self._rejected_profiles_for_members(
                    mstate, group_members[gid], segs_by_id, rejection_index=rejection_index,
                )
                if pid not in rej_pids:
                    prof = profiles_by_id[pid]
                    valid_sugg_by_group[gid] = {
                        "profile_id": pid,
                        "profile_version": int(prof.get("version", 1)),
                        "suggested_name": prof["display_name"],
                        "confidence_band": sugg.get("confidence_band", "medium"),
                    }

        auth_gens = _consent_generations(settings, mstate)
        track_tokens: dict[tuple[str, str], list | None] = {}
        overlap_index: dict | None = None
        can_enroll_by_sid: dict[str, bool] | None = {} if out_ctx is not None else None
        track_token_by_sid: dict[str, list | None] | None = {} if out_ctx is not None else None
        seg_view: dict[str, dict] = {}
        group_confirmed_counts: dict[str, int] = {gid: 0 for gid in group_order}
        group_tentative_counts: dict[str, int] = {gid: 0 for gid in group_order}
        group_legacy_counts: dict[str, int] = {gid: 0 for gid in group_order}
        mid = meeting["id"]

        for sid, seg in segs_by_id.items():
            info = raw_segs.get(sid)
            override = seg_overrides.get(sid) or {}
            conf = confirmed_segs.get(sid)
            leg_seg = legacy_segs.get(sid)
            start_ms = seg.get("audio_start_ms")
            end_ms = seg.get("audio_end_ms")
            if not enabled and not (info or override or conf or leg_seg):
                continue
            chosen_track = None
            track_tok = None
            if include_tokens and enabled and tracks:
                track_key = (seg["capture_epoch"], seg["source"])
                if track_key not in selected_tracks:
                    resolved = self._resolve_track_for_segment(meeting, seg, tracks, output_root)
                    selected_tracks[track_key] = resolved
                    track_tokens[track_key] = [resolved["source"], resolved["identity"]] if resolved else None
                elif track_key not in track_tokens:
                    resolved = selected_tracks[track_key]
                    track_tokens[track_key] = [resolved["source"], resolved["identity"]] if resolved else None
                resolved = selected_tracks[track_key]
                if resolved is None:
                    can_analyze = False
                elif end_ms - start_ms >= 2500:
                    chosen_track = resolved
                    track_tok = track_tokens[track_key]
                    if chosen_track.get("source") == "merged" and overlap_index is None:
                        overlap_index = self._build_cross_source_overlap_index(all_segs)
            can_enroll = (
                self._can_enroll_on_track(
                    chosen_track, info, seg, all_segs, overlap_index=overlap_index,
                )
                if include_tokens
                else False
            )
            if can_enroll_by_sid is not None:
                can_enroll_by_sid[sid] = can_enroll
                track_token_by_sid[sid] = track_tok

            entry, gid, counter_kind = self._build_segment_view_entry(
                meeting_id=mid,
                sid=sid,
                seg=seg,
                audio_stamp=audio_stamps[sid],
                auth_gens=auth_gens,
                track_token=track_tok,
                can_enroll=can_enroll,
                info=info,
                override=override,
                conf=conf,
                leg_seg=leg_seg,
                group_index=group_index,
                group_labels=group_labels,
                legacy_groups=legacy_groups,
                valid_sugg_by_group=valid_sugg_by_group,
                profiles_by_id=profiles_by_id,
                rejection_index=rejection_index,
                include_tokens=include_tokens,
            )
            if gid and counter_kind == "confirmed":
                group_confirmed_counts[gid] += 1
            elif gid and counter_kind == "tentative":
                group_tentative_counts[gid] += 1
            elif gid and counter_kind == "legacy":
                group_legacy_counts[gid] += 1
            seg_view[sid] = entry

        if not include_tokens:
            return {
                "schema_version": SCHEMA_VERSION,
                "feature_enabled": settings["enabled"],
                "enabled": bool(mstate.get("enabled", False)),
                "match_enabled": bool(mstate.get("match_enabled", True)),
                "version": int(mstate.get("version", 0)),
                "segments": seg_view,
            }

        used = {s.get("segment_id") for _, s in _active_samples_by_project(db, meeting["project_id"])
                if s["state"] in {"active", "waiting_vault"} and s.get("meeting_id") == mid}
        self._voice_scopes(seg_view, mstate, group_members, segs_by_id, meeting, used)
        groups_out = []
        groups_by_id: dict[str, dict] = {}
        for gid in group_order:
            g_entry = self._build_group_summary_entry(
                meeting_id=mid,
                gid=gid,
                idx=group_index[gid],
                members=group_members[gid],
                seg_view=seg_view,
                auth_gens=auth_gens,
                glbl=group_labels.get(gid),
                lgrp=legacy_groups.get(gid),
                vsugg=valid_sugg_by_group.get(gid),
                c_cnt=group_confirmed_counts[gid],
                t_cnt=group_tentative_counts[gid],
                l_cnt=group_legacy_counts[gid],
                profiles_by_id=profiles_by_id,
                current_digest=current_digest,
            )
            groups_out.append(g_entry)
            if out_ctx is not None:
                groups_by_id[gid] = g_entry

        has_stale_raw_sugg = bool(
            mstate.get("suggestions_stale")
            or (
                current_digest is not None
                and any(
                    s.get("match_snapshot_digest") != current_digest
                    for s in group_suggestions.values()
                )
            )
        )

        tentative_token_pairs = sorted(
            [g["group_id"], g["group_state_token"]]
            for g in groups_out
            if (g.get("tentative_count") or 0) > 0
        )
        tentative_state_token = (
            _sha256_json({
                "mid": mid,
                "authorization": auth_gens,
                "tentative_groups": tentative_token_pairs,
            })[:24]
            if tentative_token_pairs
            else None
        )

        v_digest, v_samples = self._digest_from_cohort(cohort, settings, include_meeting_gen=False)
        vault_warning = (
            self._resolve_vault_warning(
                owner["project_id"],
                owner["id"],
                settings,
                v_digest,
                profiles_by_id,
                {item["profile_id"] for item in v_samples},
                for_meeting=True,
            )
            if enabled and mstate.get("match_enabled", True)
            else None
        )

        history_required, consent_token = self._analysis_scope(
            meeting, mstate, settings, all_segs, audio_stamps=audio_stamps,
        )
        if out_ctx is not None:
            out_ctx.update({
                "segs_by_id": segs_by_id,
                "audio_stamps": audio_stamps,
                "auth_gens": auth_gens,
                "profiles_by_id": profiles_by_id,
                "current_digest": current_digest,
                "eligible_profile_ids": eligible_profile_ids,
                "can_enroll_by_sid": can_enroll_by_sid,
                "track_token_by_sid": track_token_by_sid,
                "group_members": group_members,
                "voice_used": used,
                "group_order": group_order,
                "group_index": group_index,
                "groups_by_id": groups_by_id,
                "valid_sugg_by_group": valid_sugg_by_group,
                "rejection_index": rejection_index,
            })
        return {
            "schema_version": SCHEMA_VERSION,
            "feature_enabled": settings["enabled"],
            "voice_registered": cohort["registered"].get(meeting["id"], []) if enabled else [],
            "voice_pending": [
                {"sample_id": sample_id, "profile_id": pending["profile_id"],
                 "name": pending["requested_name"],
                 "message": "录音保存后自动核验" if pending.get("await_file") else "正在本机处理声纹"}
                for sample_id, pending in cohort["waiting_vault_owner"]
                if enabled and pending.get("automatic") and pending["meeting_id"] == meeting["id"]
            ],
            "history_consent_required": history_required,
            "consent_token": consent_token,
            "tentative_state_token": tentative_state_token,
            "enabled": bool(mstate.get("enabled", False)),
            "match_enabled": bool(mstate.get("match_enabled", True)),
            "version": int(mstate.get("version", 0)),
            "can_analyze": can_analyze,
            "analysis": public_job,
            "groups": groups_out,
            "segments": seg_view,
            "can_undo": _can_undo(settings, mstate),
            "active_profile_count": len(eligible_profile_ids),
            "suggestions_stale": has_stale_raw_sugg,
            "vault_warning": vault_warning,
        }

    def _refresh_view_after_label(
        self,
        view: dict,
        ctx: dict,
        meeting: dict,
        settings: dict,
        mstate: dict,
        delta: dict,
    ) -> dict:
        """Incrementally update only segments and groups affected by apply_label."""
        mid = meeting["id"]
        segs_by_id = ctx["segs_by_id"]
        audio_stamps = ctx["audio_stamps"]
        auth_gens = ctx["auth_gens"]
        profiles_by_id = ctx["profiles_by_id"]
        current_digest = ctx["current_digest"]
        eligible_profile_ids = ctx["eligible_profile_ids"]
        can_enroll_by_sid = ctx["can_enroll_by_sid"]
        track_token_by_sid = ctx["track_token_by_sid"]

        raw_segs = mstate.get("segments") or {}
        confirmed_segs = mstate.get("confirmed_segments") or {}
        group_labels = mstate.get("group_labels") or {}
        seg_overrides = mstate.get("segment_overrides") or {}
        group_suggestions = mstate.get("group_suggestions") or {}
        legacy_groups = mstate.get("legacy_review_groups") or {}
        legacy_segs = mstate.get("legacy_review_segments") or {}
        seg_view = view["segments"]

        put_map = delta.get("put") or {}
        del_map = delta.get("delete") or {}
        rej_changed = ("rejection_records_len" in delta) or ("rejection_records" in delta)
        rejection_index = self._build_rejection_index(mstate) if rej_changed else ctx["rejection_index"]

        ov_put = put_map.get("segment_overrides") or {}
        ov_del = del_map.get("segment_overrides") or ()
        membership_changed = False
        for sid, old_ov in ov_put.items():
            if (old_ov or {}).get("manual_group") != (seg_overrides.get(sid) or {}).get("manual_group"):
                membership_changed = True
                break
        if not membership_changed:
            for sid in ov_del:
                if (seg_overrides.get(sid) or {}).get("manual_group") is not None:
                    membership_changed = True
                    break

        old_group_index = ctx["group_index"]
        if membership_changed:
            first_seen: dict[str, int] = {}
            group_members: dict[str, list[str]] = {}
            for idx_seg, sid in enumerate(segs_by_id):
                info = raw_segs.get(sid)
                override = seg_overrides.get(sid) or {}
                gid = override.get("manual_group") or (info.get("group") if info else None)
                if gid:
                    if gid not in group_members:
                        first_seen[gid] = idx_seg
                        group_members[gid] = []
                    group_members[gid].append(sid)
            group_order = sorted(
                group_members.keys(),
                key=lambda gid: (-len(group_members[gid]), first_seen[gid]),
            )
            group_index = {gid: idx + 1 for idx, gid in enumerate(group_order)}
        else:
            group_members = ctx["group_members"]
            group_order = ctx["group_order"]
            group_index = old_group_index

        group_level_changed_gids: set[str] = set()
        for field in ("group_labels", "group_suggestions", "legacy_review_groups"):
            group_level_changed_gids.update((put_map.get(field) or {}).keys())
            group_level_changed_gids.update(del_map.get(field) or ())
        if rej_changed:
            for gid in group_order:
                if gid in group_suggestions or gid in group_labels:
                    group_level_changed_gids.add(gid)

        dirty_sids: set[str] = set()
        dirty_gids: set[str] = set(group_level_changed_gids)
        for field in ("confirmed_segments", "segment_overrides", "legacy_review_segments"):
            dirty_sids.update((put_map.get(field) or {}).keys())
            dirty_sids.update(del_map.get(field) or ())
        for sid in list(dirty_sids):
            if sid not in segs_by_id:
                dirty_sids.discard(sid)
                continue
            old_ov = ov_put.get(sid)
            new_ov = seg_overrides.get(sid) or {}
            base_gid = (raw_segs.get(sid) or {}).get("group")
            old_gid = (old_ov or {}).get("manual_group") or base_gid
            new_gid = new_ov.get("manual_group") or base_gid
            if old_gid:
                dirty_gids.add(old_gid)
            if new_gid:
                dirty_gids.add(new_gid)

        valid_sugg_by_group = dict(ctx["valid_sugg_by_group"])
        for gid in list(valid_sugg_by_group):
            if gid not in group_members:
                del valid_sugg_by_group[gid]
        for gid in dirty_gids:
            if gid not in group_members:
                valid_sugg_by_group.pop(gid, None)
                continue
            prev_vsugg = valid_sugg_by_group.get(gid)
            sugg = group_suggestions.get(gid)
            new_vsugg = None
            if sugg and current_digest:
                pid = sugg.get("profile_id")
                if pid in eligible_profile_ids and sugg.get("match_snapshot_digest") == current_digest:
                    rej_pids = self._rejected_profiles_for_members(
                        mstate, group_members[gid], segs_by_id, rejection_index=rejection_index,
                    )
                    if pid not in rej_pids:
                        prof = profiles_by_id[pid]
                        new_vsugg = {
                            "profile_id": pid,
                            "profile_version": int(prof.get("version", 1)),
                            "suggested_name": prof["display_name"],
                            "confidence_band": sugg.get("confidence_band", "medium"),
                        }
            if new_vsugg is not None:
                valid_sugg_by_group[gid] = new_vsugg
            else:
                valid_sugg_by_group.pop(gid, None)
            if new_vsugg != prev_vsugg:
                group_level_changed_gids.add(gid)

        for gid in group_level_changed_gids:
            members = group_members.get(gid)
            if members:
                dirty_sids.update(members)

        for sid in dirty_sids:
            entry, _, _ = self._build_segment_view_entry(
                meeting_id=mid,
                sid=sid,
                seg=segs_by_id[sid],
                audio_stamp=audio_stamps[sid],
                auth_gens=auth_gens,
                track_token=track_token_by_sid[sid],
                can_enroll=can_enroll_by_sid[sid],
                info=raw_segs.get(sid),
                override=seg_overrides.get(sid) or {},
                conf=confirmed_segs.get(sid),
                leg_seg=legacy_segs.get(sid),
                group_index=group_index,
                group_labels=group_labels,
                legacy_groups=legacy_groups,
                valid_sugg_by_group=valid_sugg_by_group,
                profiles_by_id=profiles_by_id,
                rejection_index=rejection_index,
            )
            seg_view[sid] = entry

        old_groups_by_id = ctx["groups_by_id"]
        groups_out = []
        for gid in group_order:
            idx = group_index[gid]
            members = group_members[gid]
            if gid in dirty_gids or gid not in old_groups_by_id:
                if old_group_index.get(gid) != idx:
                    for sid in members:
                        if sid in seg_view:
                            seg_view[sid]["group_number"] = idx
                c_cnt = t_cnt = l_cnt = 0
                lgrp = legacy_groups.get(gid)
                for sid in members:
                    st = seg_view[sid]["state"]
                    if st == "confirmed":
                        c_cnt += 1
                    elif st == "tentative_group":
                        t_cnt += 1
                    elif st == "legacy_review":
                        if seg_view[sid].get("legacy_review_scope") == "group":
                            l_cnt += 1
                        elif lgrp is not None:
                            leg_seg = legacy_segs.get(sid)
                            if leg_seg and _same_stored_name(leg_seg, lgrp):
                                l_cnt += 1
                g_entry = self._build_group_summary_entry(
                    meeting_id=mid,
                    gid=gid,
                    idx=idx,
                    members=members,
                    seg_view=seg_view,
                    auth_gens=auth_gens,
                    glbl=group_labels.get(gid),
                    lgrp=lgrp,
                    vsugg=valid_sugg_by_group.get(gid),
                    c_cnt=c_cnt,
                    t_cnt=t_cnt,
                    l_cnt=l_cnt,
                    profiles_by_id=profiles_by_id,
                    current_digest=current_digest,
                )
            else:
                g_entry = dict(old_groups_by_id[gid])
                if g_entry["group_number"] != idx:
                    g_entry["group_number"] = idx
                    if not g_entry.get("has_group_label"):
                        g_entry["label_display"] = f"声音 {idx}"
                    for sid in members:
                        if sid in seg_view:
                            seg_view[sid]["group_number"] = idx
            groups_out.append(g_entry)

        has_stale_raw_sugg = bool(
            mstate.get("suggestions_stale")
            or (
                current_digest is not None
                and any(
                    s.get("match_snapshot_digest") != current_digest
                    for s in group_suggestions.values()
                )
            )
        )
        tentative_token_pairs = sorted(
            [g["group_id"], g["group_state_token"]]
            for g in groups_out
            if (g.get("tentative_count") or 0) > 0
        )
        tentative_state_token = (
            _sha256_json({
                "mid": mid,
                "authorization": auth_gens,
                "tentative_groups": tentative_token_pairs,
            })[:24]
            if tentative_token_pairs
            else None
        )
        self._voice_scopes(seg_view, mstate, group_members, segs_by_id, meeting, ctx["voice_used"])
        view["groups"] = groups_out
        view["tentative_state_token"] = tentative_state_token
        view["version"] = int(mstate.get("version", 0))
        view["can_undo"] = _can_undo(settings, mstate)
        view["suggestions_stale"] = has_stale_raw_sugg
        return view

    def _tracks_watermark(self, meeting: dict, settings: dict, mstate_enabled: bool, output_root: Path) -> tuple:
        if not (settings["enabled"] and mstate_enabled):
            return (str(output_root), False, ())
        tracks = self._saved_tracks(meeting)
        original = meeting.get("audio_import") or {}
        imp_digest = original.get("audio_digest")
        items = []
        for rec in tracks:
            chosen = rec
            if rec.get("source") == "file" and not rec.get("closed_identity"):
                if original.get("original_path") == rec.get("path") and original.get("import_id") == rec.get("epoch"):
                    receipt = original.get("verified_speaker_source") or {}
                    verified = (
                        receipt.get("identity")
                        if receipt.get("digest") == imp_digest
                        else self._verified_imports.get((meeting["id"], imp_digest))
                    )
                    if verified:
                        chosen = {**rec, "closed_identity": verified}
            ident = audio_file_identity(meeting, chosen, output_root)
            items.append((
                rec.get("id"),
                rec.get("epoch"),
                rec.get("source"),
                tuple(ident) if ident is not None else None,
            ))
        merged = meeting.get("merged_audio") or {}
        if merged.get("state") == "saved":
            m_ident = audio_file_identity(meeting, merged, output_root)
            items.append(("__merged__", None, "merged", tuple(m_ident) if m_ident is not None else None))
        return (str(output_root), True, tuple(items))

    def _is_read_only_tx(self, db) -> bool:
        tx_local = getattr(self.wb.store, "_tx_local", None)
        active = getattr(tx_local, "active", None) if tx_local is not None else None
        if not active or db not in active:
            return False
        return bool(active[db][0])

    def _meeting_view_watermark(
        self,
        db,
        owner: dict,
        meeting: dict,
        raw_meeting: str,
        settings: dict,
        raw_mstate: str | None,
        cohort: dict,
        tracks_sig: tuple,
        external_ver: int,
        health_sig: str,
    ) -> tuple | None:
        mid = meeting["id"]
        seg_meta = db.execute(
            """SELECT COUNT(*),
                      COALESCE(MAX(event_seq), 0),
                      COALESCE(SUM(text_len), 0),
                      COALESCE(SUM(transcript_disputed), 0),
                      COALESCE(SUM(CASE WHEN type='transcript.retracted' THEN 1 ELSE 0 END), 0),
                      COALESCE(SUM(CASE WHEN type='transcript.final' THEN 1 ELSE 0 END), 0)
               FROM wb_segment_meta
               WHERE meeting_id=?""",
            (mid,),
        ).fetchone()
        seg_meta_sig = tuple(seg_meta) if seg_meta else (0, 0, 0, 0, 0, 0)
        # Same-length corrections depend on the sequence even when aggregate
        # counts do not change. A legacy schema may lack one of its triggers.
        dep_seq = self.wb.store.speaker_dep_seq(db, f"seg:{mid}")
        if dep_seq is None:
            return None
        overlay_row = db.execute(
            """SELECT COUNT(*), COALESCE(MAX(id), ''), COALESCE(SUM(length(data)), 0)
               FROM records
               WHERE kind=? AND id>=? AND id<?""",
            (LIVE_SEG_KIND, mid + ":", mid + ";"),
        ).fetchone()
        overlay_sig = tuple(overlay_row) if overlay_row else (0, "", 0)
        meeting_sig = hashlib.blake2b(raw_meeting.encode("utf-8"), digest_size=16).digest()
        mstate_sig = (
            hashlib.blake2b(raw_mstate.encode("utf-8"), digest_size=16).digest()
            if raw_mstate is not None
            else None
        )
        settings_sig = (
            settings["enabled"],
            settings["auto_enable_new_meetings"],
            settings["live_suggestions_enabled"],
            settings["version"],
            settings["match_auth_generation"],
            settings["global_consent_gen"],
        )
        profiles_sig = tuple(
            (
                pid,
                p.get("display_name"),
                p.get("state"),
                int(p.get("version", 1)),
                float(p.get("created_at") or 0.0),
            )
            for pid, p in sorted(cohort["profiles_by_id"].items())
        )
        samples_sig = tuple(
            (s["profile_id"], s["sample_id"], s["physical_version"], s["model_generation"])
            for s in cohort["active_samples"]
        )
        fence = getattr(self.wb.store, "_speaker_restore_fence", None)
        fence_sig = bool(fence.current(db)) if fence is not None else None
        return (
            external_ver,
            owner["project_id"],
            owner["id"],
            mid,
            meeting_sig,
            mstate_sig,
            settings_sig,
            seg_meta_sig,
            dep_seq,
            overlay_sig,
            profiles_sig,
            samples_sig,
            tuple(cohort["registered"].get(mid, [])),
            tuple((sid, sample["version"], sample.get("await_file")) for sid, sample in cohort["waiting_vault_owner"]
                  if sample.get("automatic") and sample["meeting_id"] == mid),
            health_sig,
            tracks_sig,
            fence_sig,
        )

    def meeting_view(
        self, actor: dict, mid: str, *, cache_deadlines: list[float] | None = None, meta_out: dict | None = None,
    ) -> dict:
        version = self.wb.store.sync_external_version()
        external_ver = getattr(self.wb.store, "external_version", 0)
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting, raw_meeting = self._meeting_with_raw(db, owner["project_id"], mid)
            ms_row = db.execute(
                """SELECT data,
                          json_extract(data, '$.project_id'),
                          json_extract(data, '$.owner_id'),
                          json_extract(data, '$.schema_version'),
                          json_extract(data, '$.enabled')
                   FROM records WHERE kind=? AND id=?""",
                (MEETING_KIND, mid),
            ).fetchone()
            raw_mstate = ms_row[0] if ms_row is not None else None
            is_proj_mstate = bool(ms_row is not None and ms_row[1] == meeting["project_id"])
            if is_proj_mstate:
                require(ms_row[2] == owner["id"], UNAVAILABLE, 404)
            can_cache = self._is_read_only_tx(db) and (
                not is_proj_mstate or ms_row[3] == SCHEMA_VERSION
            )
            mstate_enabled = bool(ms_row[4]) if is_proj_mstate else False
            output_root = Path(self.wb.writer_for(meeting).root)
            if settings["enabled"] and mstate_enabled and meeting.get("input_kind") == "audio_file":
                self._verify_import(meeting, output_root)
            now = self.now()
            cohort = self._load_active_cohort(db, owner["project_id"], owner["id"], cache_version=version, now=now)
            cache_key = None
            health_sig = None
            if can_cache:
                health_sig = self.vault_health_signature(owner["project_id"], owner["id"])
                tracks_sig = self._tracks_watermark(meeting, settings, mstate_enabled, output_root)
                cache_key = self._meeting_view_watermark(
                    db, owner, meeting, raw_meeting, settings, raw_mstate, cohort, tracks_sig, external_ver, health_sig,
                )
                with self._cache_lock:
                    cached = self._meeting_view_cache.get(cache_key)
                    if cached is not None:
                        self._meeting_view_cache.move_to_end(cache_key)
                if cached is not None:
                    cached_view, valid_from, valid_until, meeting_ver = cached
                    if valid_from <= now < valid_until:
                        if cache_deadlines is not None:
                            cache_deadlines.append(valid_until)
                        if meta_out is not None:
                            meta_out.update(
                                valid_from=now,
                                min_next_expiry_ts=valid_until,
                                meeting_version=meeting_ver,
                                now=now,
                            )
                        return self._clone_meeting_view(cached_view)
                    with self._cache_lock:
                        self._evict_meeting_view_key_locked(cache_key)

            if is_proj_mstate:
                parsed_mstate = json.loads(raw_mstate)
                state = self._ensure_schema_v3(db, parsed_mstate, persist=False)
                self._merge_live_overlays_into(db, state)
            else:
                state = self._empty_meeting_state(meeting, owner["id"], settings)
            if settings["enabled"] and state["enabled"] and not mstate_enabled and meeting.get("input_kind") == "audio_file":
                self._verify_import(meeting, output_root)
            local_meta: dict = {}
            view = self._project_meeting_view(
                db, owner, meeting, settings, mstate=state, cache_version=version,
                cache_deadlines=cache_deadlines, cache_meta=local_meta, cohort=cohort, now=now,
            )
            if meta_out is not None:
                meta_out.update(
                    valid_from=local_meta["valid_from"],
                    min_next_expiry_ts=local_meta["min_next_expiry_ts"],
                    meeting_version=local_meta["meeting_version"],
                    now=local_meta["now"],
                )
            if (
                can_cache
                and cache_key is not None
                and not local_meta.get("job_expired")
                and not cohort["any_expired_project"]
                and local_meta["valid_from"] < local_meta["min_next_expiry_ts"]
            ):
                self.wb.store.sync_external_version()
                if (
                    getattr(self.wb.store, "external_version", 0) == external_ver
                    and self.vault_health_signature(owner["project_id"], owner["id"]) == health_sig
                ):
                    cached_copy = self._clone_meeting_view(view)
                    est_bytes = self._estimate_meeting_view_bytes(cached_copy)
                    valid_from = max(local_meta["valid_from"], cohort["valid_from"])
                    scope = cache_key[1:4]
                    with self._cache_lock:
                        if getattr(self.wb.store, "external_version", 0) == external_ver:
                            if not self._meeting_view_cache:
                                self._meeting_view_cache_bytes = 0
                                self._meeting_view_entry_bytes.clear()
                                self._meeting_view_keys_by_scope.clear()
                            stale_ext = [k for k in self._meeting_view_cache if k[0] != external_ver]
                            for stale_key in stale_ext:
                                self._evict_meeting_view_key_locked(stale_key)
                            old_scope_key = self._meeting_view_keys_by_scope.get(scope)
                            if old_scope_key is not None and old_scope_key != cache_key:
                                self._evict_meeting_view_key_locked(old_scope_key)
                            if cache_key in self._meeting_view_cache:
                                self._meeting_view_cache_bytes = max(
                                    0, self._meeting_view_cache_bytes - self._meeting_view_entry_bytes.pop(cache_key, 0)
                                )
                            self._meeting_view_cache[cache_key] = (
                                cached_copy,
                                valid_from,
                                local_meta["min_next_expiry_ts"],
                                local_meta["meeting_version"],
                            )
                            self._meeting_view_keys_by_scope[scope] = cache_key
                            self._meeting_view_entry_bytes[cache_key] = est_bytes
                            self._meeting_view_cache_bytes += est_bytes
                            self._meeting_view_cache.move_to_end(cache_key)
                            while (
                                len(self._meeting_view_cache) > self._MEETING_VIEW_CACHE_MAXSIZE
                                or (
                                    len(self._meeting_view_cache) > 1
                                    and self._meeting_view_cache_bytes > self._MEETING_VIEW_CACHE_MAX_BYTES
                                )
                            ):
                                oldest_key, _ = self._meeting_view_cache.popitem(last=False)
                                self._meeting_view_cache_bytes = max(
                                    0, self._meeting_view_cache_bytes - self._meeting_view_entry_bytes.pop(oldest_key, 0)
                                )
                                if self._meeting_view_keys_by_scope.get(oldest_key[1:4]) == oldest_key:
                                    self._meeting_view_keys_by_scope.pop(oldest_key[1:4], None)
            return view

    def set_meeting_consent(self, actor: dict, mid: str, req: MeetingSpeakerConsent) -> dict:
        if req.enabled:
            self._prepare_import(actor, mid, enabling=True)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            if req.enabled:
                require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            overlay_sids: set[str] = set()
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, overlay_sids_out=overlay_sids)
            prev_enabled = bool(mstate.get("enabled", False))
            prev_match = bool(mstate.get("match_enabled", True))
            mstate["enabled"] = req.enabled
            if prev_enabled != req.enabled:
                mstate["consent_gen"] += 1
            if req.match_enabled is not None:
                mstate["match_enabled"] = req.match_enabled
            if prev_enabled != mstate["enabled"] or prev_match != mstate["match_enabled"]:
                mstate["match_gen"] = int(mstate.get("match_gen", 1)) + 1
            if not req.enabled:
                mstate["analysis_job"] = {"state": "idle"}
                self._revoke_session(mstate)
                mstate["group_suggestions"] = {}
                self._scrub_undo_suggestions_in(db, mstate, None)
                for sid, sample in _active_samples_by_project(db, owner["project_id"]):
                    if (sample.get("owner_id") == owner["id"] and sample.get("meeting_id") == mid
                            and sample.get("state") == "waiting_vault"):
                        self._freeze_sample(db, sid, sample)
            elif not mstate["match_enabled"]:
                mstate["group_suggestions"] = {}
                self._scrub_undo_suggestions_in(db, mstate, None)
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self._save_meeting_state_in(db, mid, mstate, overlay_sids)
            return self._project_meeting_view(db, owner, meeting, settings, mstate=mstate)

    def _build_analysis_manifest(
        self,
        db,
        meeting: dict,
    ) -> tuple[list[dict], dict[str, dict], float]:
        """Build authoritative expected-segments manifest directly from all valid timed wb_segments.
        Fails if ANY timed segment lacks a readable saved audio track on disk (G6).
        """
        tracks = self._saved_tracks(meeting)
        require(bool(tracks), "本场尚无已保存的录音文件，请等待录音结束或导入完成后再分析", 409)
        segs = self._meeting_segments(db, meeting)
        timed = [s for s in segs if _segment_basis(s)]
        require(bool(timed), "本场尚无带时间轴的稳定转写段落", 409)
        require(
            len(timed) <= MAX_ANALYZE_SEGMENTS,
            f"本场有效发言超过 {MAX_ANALYZE_SEGMENTS} 段上限，暂不支持整场离线分人",
            409,
        )

        output_root_str = str(self.wb.writer_for(meeting).root)
        output_root = Path(output_root_str)
        expected_segments: dict[str, dict] = {}
        tracks_by_key: dict[tuple[str, str], dict] = {}
        track_order: list[tuple[str, str]] = []
        total_duration_ms = 0
        seen_track_durations: set[tuple[str, str]] = set()
        selected_tracks = {}

        for s in timed:
            key = (s["capture_epoch"], s["source"])
            if key not in selected_tracks:
                selected_tracks[key] = self._resolve_track_for_segment(meeting, s, tracks, output_root)
            chosen = selected_tracks[key]
            require(
                chosen is not None,
                "本场部分发言缺少对应的已保存录音轨，无法生成完整分人结果，已保留原有分人状态",
                409,
            )
            sid = s["segment_id"]
            ep = str(chosen.get("epoch") or s.get("capture_epoch") or "import")
            src = str(chosen.get("source") or s.get("source") or "file")
            s_ms = int(s["audio_start_ms"])
            e_ms = int(s["audio_end_ms"])
            expected_segments[sid] = {
                "epoch": ep,
                "source": src,
                **_audio_stamp(s),
                "audio_identity": chosen["identity"],
                "revision": int(s.get("revision", 1)),
                "start_ms": s_ms,
                "end_ms": e_ms,
            }
            tkey = (ep, src)
            if tkey not in tracks_by_key:
                track_order.append(tkey)
                tracks_by_key[tkey] = {
                    "output_root": output_root_str,
                    "audio_path": str(chosen["path"]),
                    "audio_identity": chosen["identity"],
                    "source": src,
                    "epoch": ep,
                    "duration_ms": int(chosen.get("duration_ms") or 0),
                    "segments": [],
                }
            tracks_by_key[tkey]["segments"].append({
                "segment_id": sid,
                "start_ms": s_ms,
                "end_ms": e_ms,
            })
            if tkey not in seen_track_durations:
                seen_track_durations.add(tkey)
                total_duration_ms += max(int(chosen.get("duration_ms") or 0), e_ms)

        tracks_wire = [tracks_by_key[k] for k in track_order]
        return tracks_wire, expected_segments, total_duration_ms / 1000.0

    def trigger_analysis(self, actor: dict, mid: str, req: MeetingAnalyzeRequest) -> dict:
        self._prepare_import(actor, mid)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            self._sweep_stale_analysis_jobs_in(db, owner["project_id"])
            settings = self._settings_in(db)
            require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            meeting = self._meeting(db, owner["project_id"], mid)
            overlay_sids: set[str] = set()
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, overlay_sids_out=overlay_sids)
            _require_enabled(settings, mstate)
            _, expected, _ = self._build_analysis_manifest(db, meeting)
            all_segs = self._meeting_segments(db, meeting)
            history, consent = self._analysis_scope(meeting, mstate, settings, all_segs)
            if history or req.include_history:
                require(req.include_history, "请先确认允许处理整场历史录音，包括曾关闭识别的时段", 409,
                        code="speaker_history_consent_required")
                _require_token(consent, req.expected_consent_token)
                mstate["history_grant_gen"] = int(mstate.get("history_grant_gen", 0)) + 1
                _, consent = self._analysis_scope(meeting, mstate, settings, all_segs)
            self._retain_import_receipt(db, meeting)
            cur_job = mstate.get("analysis_job") or {}
            require(cur_job.get("state") not in {"queued", "running"}, "本场发言人分析正在进行中，请稍候", 409)
            now = self.now()
            job_id = secrets.token_hex(16)
            if req.match_enabled is not None:
                if bool(mstate.get("match_enabled", True)) != req.match_enabled:
                    mstate["match_gen"] = int(mstate.get("match_gen", 1)) + 1
                mstate["match_enabled"] = req.match_enabled
            mstate["analysis_job"] = {
                "job_id": job_id,
                "state": "queued",
                "consent_token": consent,
                "include_history": req.include_history,
                "audio_manifest": self._manifest_digest(expected),
                "updated_at": now,
                "queued_expires_at": now + QUEUED_JOB_TTL_SECONDS,
                "attempt": int(cur_job.get("attempt", 0)) + 1,
                "error": None,
            }
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self._save_meeting_state_in(db, mid, mstate, overlay_sids)
            self._wake_after_commit(db)
            return self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)

    def apply_label(self, actor: dict, mid: str, req: MeetingLabelAction) -> dict:
        self._prepare_import(actor, mid)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            overlay_sids: set[str] = set()
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, overlay_sids_out=overlay_sids)
            _require_enabled(settings, mstate)
            if self._sweep_expired_samples(db, owner["project_id"]):
                settings = self._settings_in(db)
            all_segs = self._meeting_segments(db, meeting)
            segs_by_id = {s["segment_id"]: s for s in all_segs}

            if req.action == "undo":
                require(_can_undo(settings, mstate), "没有可撤销的本轮发言人标注操作", 409)
                entries = self._load_undo_entries(db, mstate)
                require(bool(entries), "没有可撤销的本轮发言人标注操作", 409)
                previous = entries.pop()
                _apply_undo_entry(mstate, previous)
                self._invalidate_reassigned(db, meeting, mstate)
                current_digest, _ = self._compute_match_snapshot_digest(
                    db, owner["project_id"], owner["id"], settings, mstate
                )
                mstate["group_suggestions"] = {
                    gid: suggestion for gid, suggestion in mstate["group_suggestions"].items()
                    if current_digest and suggestion.get("match_snapshot_digest") == current_digest
                }
                changed_groups = self._reconcile_segment_basis(mstate, segs_by_id)
                anchors = self._anchored_groups(mstate)
                mstate["group_labels"] = {
                    gid: label for gid, label in mstate["group_labels"].items() if gid in anchors
                }
                self._save_undo_entries(db, mstate, entries)
                if changed_groups:
                    self._scrub_undo_suggestions_in(db, mstate, changed_groups)
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self._save_meeting_state_in(db, mid, mstate, overlay_sids)
                return self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)

            # Single projection supplies concurrency tokens, eligible members, and reusable context.
            view_ctx: dict = {}
            view = self._project_meeting_view(
                db, owner, meeting, settings, mstate=mstate, all_segs=all_segs, out_ctx=view_ctx,
            )
            delta = self._apply_previewed_label(db, owner, settings, mstate, req, view, segs_by_id)
            invalidated = self._invalidate_reassigned(db, meeting, mstate)
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self._save_meeting_state_in(db, mid, mstate, overlay_sids)
            if req.remember_days:
                notice = self._remember_named_voice(db, owner, meeting, settings, mstate, req, view, segs_by_id)
                result = self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)
                result["voice_notice"] = notice
                return result
            if invalidated:
                return self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)
            return self._refresh_view_after_label(view, view_ctx, meeting, settings, mstate, delta)

    def _apply_previewed_label(
        self, db, owner: dict, settings: dict, mstate: dict, req: MeetingLabelAction, view: dict, segments: dict,
    ) -> dict:
        rows = view["segments"]
        action = req.action
        gid = req.group_id
        sid = req.segment_id
        groups = {group["group_id"]: group for group in view["groups"]}
        group = groups.get(gid) or {}
        row = rows.get(sid) or {}
        if action in GROUP_ACTIONS or action == "merge_groups":
            _require_token(group.get("group_state_token"), req.expected_group_token)
            if action == "merge_groups":
                target = groups.get(req.target_group_id) or {}
                _require_token(target.get("group_state_token"), req.expected_target_group_token)
        elif action in SEGMENT_ACTIONS:
            _require_token(row.get("segment_state_token"), req.expected_segment_token)

        if action in {"name_group", "name_segment"} and req.profile_id:
            profile = _get(db, PROFILE_KIND, req.profile_id)
            require(
                profile and profile.get("project_id") == owner["project_id"] and profile.get("owner_id") == owner["id"]
                and profile.get("state") in {"active", "paused"},
                "找不到目标声纹档案", 404,
            )
        if action == "confirm_suggestion":
            # Projection has already checked active samples, digest, profile ownership and rejections.
            require(group.get("suggested_profile_id") == req.profile_id,
                    "声纹建议已失效或已变更，请刷新后重试", 409, code="speaker_state_conflict")
        if action in {"confirm_legacy_segment", "clear_legacy_segment"}:
            require(row.get("state") == "legacy_review", "找不到待复核的历史单句标注", 409)
        if action in {"confirm_legacy_group", "clear_legacy_group"}:
            require(group.get("legacy_review_name"), "找不到待复核的历史分组标注", 409)
        if action == "confirm_tentative_segment":
            require(row.get("state") == "tentative_group", "该句已不在待核对范围内", 409)
        if action == "confirm_tentative_group":
            require(group.get("tentative_count"), "该组暂无新增待核对发言", 409)
        if action == "confirm_all_tentative":
            require(
                (view.get("analysis") or {}).get("state") not in {"queued", "running"},
                "离线发言人分析进行中，请待校准完成后再批量确认",
                409,
                code="speaker_state_conflict",
            )
            require(
                bool(view.get("tentative_state_token")),
                "当前暂无待核对的同组新增发言",
                409,
                code="speaker_state_conflict",
            )
            _require_token(view.get("tentative_state_token"), req.expected_tentative_token)

        before_dicts = {field: dict(mstate[field]) for field in HISTORY_DICT_FIELDS}
        before_rej = list(mstate["rejection_records"])
        gens = _history_generations(settings, mstate)
        members = [key for key, entry in rows.items() if entry.get("group") == gid] if gid else []
        confirmed = mstate["confirmed_segments"]
        overrides = mstate["segment_overrides"]
        reviews = mstate["legacy_review_segments"]

        def manual_basis(key: str) -> dict:
            return {**_audio_stamp(segments[key]), "provenance": "manual"}

        naming_batch = secrets.token_hex(16) if action == "name_group" else None

        def confirm(key: str, name: str, profile_id: str | None) -> None:
            confirmed[key] = {"display_name": name, "profile_id": profile_id, **manual_basis(key)}
            if naming_batch:
                confirmed[key]["naming_batch"] = naming_batch
            reviews.pop(key, None)

        if action == "name_segment":
            confirm(sid, req.display_name, req.profile_id)
            override = dict(overrides.get(sid) or {})
            override.pop("cleared", None)
            override.update(confirmed[sid])
            if req.profile_id is None:
                override.pop("profile_id", None)
            overrides[sid] = override

        elif action in {"clear_segment", "clear_legacy_segment"}:
            override = dict(overrides.get(sid) or {})
            override.pop("display_name", None)
            override.pop("profile_id", None)
            override.update(cleared=True, **manual_basis(sid))
            overrides[sid] = override
            confirmed.pop(sid, None)
            reviews.pop(sid, None)

        elif action == "confirm_legacy_segment":
            confirm(sid, row["legacy_review_name"], row.get("legacy_review_profile_id"))

        elif action in {"confirm_tentative_segment", "confirm_tentative_group"}:
            targets = [sid] if action == "confirm_tentative_segment" else members
            for key in targets:
                entry = rows[key]
                if entry["state"] == "tentative_group":
                    confirm(key, entry["tentative_display_name"], entry.get("tentative_profile_id"))

        elif action == "confirm_all_tentative":
            for key, entry in rows.items():
                if entry.get("state") == "tentative_group":
                    confirm(key, entry["tentative_display_name"], entry.get("tentative_profile_id"))

        elif action in {"name_group", "confirm_legacy_group", "confirm_suggestion"}:
            if action == "name_group":
                name, pid = req.display_name, req.profile_id
            elif action == "confirm_legacy_group":
                name, pid = group["legacy_review_name"], group.get("legacy_review_profile_id")
            else:
                name, pid = group["suggested_name"], req.profile_id
            mstate["group_labels"][gid] = {"display_name": name, "confirmed": True, "profile_id": pid}
            mstate["group_suggestions"].pop(gid, None)
            historical_name = mstate["legacy_review_groups"].pop(gid, None)
            for key in members:
                entry = rows[key]
                override = overrides.get(key) or {}
                if entry["quality"] == "overlap" or override.get("display_name"):
                    continue
                if action == "confirm_legacy_group":
                    if entry["state"] != "legacy_review":
                        continue
                    if key in reviews and not _same_stored_name(reviews[key], historical_name):
                        continue
                if action == "confirm_suggestion" and entry["state"] != "suggested":
                    continue
                if override.get("cleared"):
                    # Only an explicit rename can replace an intentional clear.
                    updated_ov = {k: v for k, v in override.items() if k != "cleared"}
                    if updated_ov.get("manual_group"):
                        overrides[key] = updated_ov
                    else:
                        overrides.pop(key, None)
                confirm(key, name, pid)

        elif action == "clear_legacy_group":
            mstate["legacy_review_groups"].pop(gid, None)

        elif action == "clear_group":
            mstate["group_labels"].pop(gid, None)
            mstate["legacy_review_groups"].pop(gid, None)
            for key in members:
                confirmed.pop(key, None)
                override = overrides.get(key) or {}
                if override.get("display_name"):
                    updated_ov = {k: v for k, v in override.items() if k not in {"display_name", "profile_id"}}
                    if updated_ov.get("manual_group"):
                        overrides[key] = updated_ov
                    else:
                        overrides.pop(key, None)

        elif action == "merge_groups":
            for key in members:
                override = dict(overrides.get(key) or {})
                override.update(manual_group=req.target_group_id, **manual_basis(key))
                overrides[key] = override
            mstate["group_labels"].pop(gid, None)
            mstate["group_suggestions"].pop(gid, None)
            mstate["legacy_review_groups"].pop(gid, None)

        elif action == "reject_suggestion":
            suggestion = mstate["group_suggestions"].pop(gid, None) or {}
            pid = req.profile_id or suggestion.get("profile_id")
            if pid:
                spans = []
                for key in members:
                    segment = segments[key]
                    spans.append({
                        "epoch": segment["capture_epoch"], "source": segment["source"],
                        "start_ms": segment["audio_start_ms"], "end_ms": segment["audio_end_ms"],
                    })
                mstate["rejection_records"].append({"profile_id": pid, "segment_ids": sorted(members), "spans": spans})
        self._prune_groups(mstate)
        delta = _build_undo_delta(before_dicts, before_rej, mstate, gens)
        entries = self._load_undo_entries(db, mstate)
        entries.append(delta)
        self._save_undo_entries(db, mstate, entries)
        return delta

    def named_export(self, actor: dict, mid: str) -> dict:
        version = self.wb.store.sync_external_version()
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            segs = self._meeting_segments(db, meeting)
            view = self._project_meeting_view(
                db, owner, meeting, settings, all_segs=segs, cache_version=version, include_tokens=False,
            )
            offsets = self._epoch_clock_offsets(meeting, segs)
            lines = [
                f"# {meeting.get('title') or '未命名会议'}（本机实名阅读稿）",
                "",
                "> 仅包含主持人在本机手动确认的发言人称呼；未确认的声纹建议、待核对同组发言与重叠片段保持匿名。",
                "",
            ]
            seg_map = view["segments"]
            for seg in segs:
                sid = seg["segment_id"]
                info = seg_map.get(sid) or {}
                # Strict real-name export boundary: ONLY state == "confirmed" exports a real name!
                if info.get("state") == "confirmed" and info.get("display_name"):
                    speaker = info["display_name"]
                elif info.get("state") == "overlap":
                    speaker = "多人同时发言"
                elif info.get("group_number"):
                    speaker = f"声音 {info['group_number']}"
                else:
                    speaker = "未分组发言人"
                ep = seg.get("capture_epoch") or ""
                offset_ms = 0 if (ep == "manual" or seg.get("source") == "file") else offsets.get(ep, 0)
                total_ms = max(0, int(seg.get("audio_start_ms") or 0) + offset_ms)
                total_sec = total_ms // 1000
                hh, rem = divmod(total_sec, 3600)
                mm, ss = divmod(rem, 60)
                ts = f"{hh:02d}:{mm:02d}:{ss:02d}" if hh > 0 else f"{mm:02d}:{ss:02d}"
                lines.append(f"- **[{ts}] {speaker}**：{(seg.get('text') or '').strip()}")
            safe_title = "".join(c for c in (meeting.get("title") or "meeting") if c not in '/\\:*?"<>|').strip() or "meeting"
            return {
                "filename": f"{safe_title}-本机实名阅读稿.md",
                "content": "\n".join(lines) + "\n",
            }

    # MARK: - Internal Native Coordinator APIs

    def pending_jobs(
        self,
        actor: dict,
        *,
        heartbeat_job_id: str | None = None,
        heartbeat_claim_token: str | None = None,
    ) -> dict:
        # Fast read-only path: avoid write-lock contention and skip ended historical meetings
        # whenever no sample expiry/freeze, removal rotation, stale job sweep, or heartbeat write is due.
        version = self.wb.store.sync_external_version()
        with self.wb.store.read_transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            project_id = agent["project_id"]
            now = self.now()
            settings = self._settings_in(db)
            cohort = self._load_active_cohort(db, project_id, owner["id"], cache_version=version)
            active_meetings = _active_meetings_by_project(db, project_id)

            needs_write = bool(cohort["any_expired_project"] or cohort["has_cleanup_pending"])
            enrollments = []
            if not needs_write:
                for sid, s in cohort["waiting_vault_owner"]:
                    if s.get("await_file") or s.get("live_capture"):
                        needs_write = True
                        break
                    if not self._pending_enrollment_valid(db, s, settings, owner):
                        needs_write = True
                        break
                    enrollments.append(self._enrollment_wire(sid, s))

            analyses = []
            active_analysis_job_id = None
            active_claim_token = None
            active_live_sessions: dict[str, dict] = {}
            if not needs_write:
                for mid, mstate in active_meetings:
                    job = mstate.get("analysis_job") or {}
                    if self._is_job_expired(job, now)[0]:
                        needs_write = True
                        break
                    if not settings["enabled"] or mstate.get("owner_id") != owner["id"]:
                        continue
                    mstate = self._ensure_schema_v3(db, mstate, persist=False)
                    if not mstate.get("enabled"):
                        continue
                    if job.get("state") == "queued" and job.get("job_id"):
                        analyses.append({"job_id": job["job_id"], "meeting_id": mid})
                    elif job.get("state") == "running" and job.get("job_id"):
                        if (
                            heartbeat_job_id
                            and heartbeat_claim_token
                            and job.get("job_id") == heartbeat_job_id
                            and hmac.compare_digest(str(job.get("claim_token") or ""), heartbeat_claim_token)
                        ):
                            needs_write = True
                            break
                        active_analysis_job_id = job["job_id"]
                        active_claim_token = job.get("claim_token")
                    session = mstate.get("active_live_session") or {}
                    valid_sess = self._valid_session(mstate, settings, session.get("capture_epoch")) if session else None
                    if valid_sess:
                        mdigest, _ = self._digest_from_cohort(
                            cohort, settings, include_meeting_gen=True, mstate=mstate,
                        )
                        live_gen_val = int(valid_sess.get("live_gen") or mstate.get("live_gen") or 1)
                        active_live_sessions[mid] = {
                            "session_id": mstate["active_live_session"].get("session_id"),
                            "match_enabled": bool(settings["live_suggestions_enabled"] and mstate.get("match_enabled", True)),
                            "match_snapshot_digest": mdigest,
                            "anchored_groups": self._anchored_raw_by_source(
                                mstate, settings, live_gen_val, db=db, live_overlays_loaded=False,
                            ),
                        }

            if not needs_write:
                if cohort["active_samples"]:
                    global_digest, _ = self._digest_from_cohort(
                        cohort, settings, include_meeting_gen=True, mstate=None,
                    )
                    v_digest, v_samples = self._digest_from_cohort(
                        cohort, settings, include_meeting_gen=False,
                    )
                else:
                    global_digest, v_digest, v_samples = None, None, []
                cached_health = self._vault_health.get((project_id, owner["id"])) or {}
                cached_v_digest = cached_health.get("vault_cohort_digest")
                cached_status = cached_health.get("status")
                payload_out = {
                    "project_id": project_id,
                    "owner_id": owner["id"],
                    "feature_enabled": settings["enabled"],
                    "live_suggestions_enabled": settings["live_suggestions_enabled"],
                    "match_auth_generation": settings["match_auth_generation"],
                    "match_snapshot_digest": global_digest,
                    "vault_cohort_digest": v_digest,
                    "reported_vault_cohort_digest": cached_v_digest,
                    "active_analysis_job_id": active_analysis_job_id,
                    "active_claim_token": active_claim_token,
                    "active_live_sessions": active_live_sessions,
                    "removals": [],
                    "enrollments": enrollments[:10],
                    "analyses": analyses[:5],
                }
                if v_digest is not None and (bool(enrollments) or v_digest != cached_v_digest or cached_status != "ready"):
                    payload_out["active_samples"] = list(v_samples)
                return payload_out

        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            project_id = agent["project_id"]
            now = self.now()
            self._sweep_expired_samples(db, project_id)
            self._sweep_stale_analysis_jobs_in(db, project_id)
            settings = self._settings_in(db)

            # Fair round-robin removal ordering so failing removals never starve items 21+ (G7).
            raw_removals: list[tuple[float, str, dict]] = []
            enrollments = []
            for sid, s in _active_samples_by_project(db, project_id):
                if s.get("owner_id") != owner["id"]:
                    continue
                if s["state"] == "waiting_vault" and (s.get("await_file") or s.get("live_capture")):
                    meeting = _get(db, "wb_meeting", s["meeting_id"])
                    if meeting:
                        segment = _get(db, "wb_segment", s["meeting_id"] + ":" + s["segment_id"])
                        track = self._resolve_track_for_segment(
                            meeting, segment or {}, self._saved_tracks(meeting), Path(self.wb.writer_for(meeting).root),
                        ) if segment else None
                        if track and track["source"] == s["source"] and self._bind_saved_voice(s, meeting, track):
                            self.wb.store._put(db, SAMPLE_KIND, sid, s)
                        elif s.get("live_capture"):
                            state = _get(db, MEETING_KIND, s["meeting_id"])
                            session = self._valid_session(state, settings, s["basis"][0])
                            if not session or session["session_id"] != s["live_capture"]["session_id"]:
                                s.update(await_file=True, live_capture=None)
                                self.wb.store._put(db, SAMPLE_KIND, sid, s)
                if s.get("state") == "waiting_vault" and not self._pending_enrollment_valid(db, s, settings, owner):
                    self._freeze_sample(db, sid, s)
                    s = _get(db, SAMPLE_KIND, sid)
                if s.get("state") == "cleanup_pending":
                    raw_removals.append((float(s.get("last_attempt_at") or 0.0), sid, s))
                elif s.get("state") == "waiting_vault":
                    if not s.get("await_file"):
                        enrollments.append(self._enrollment_wire(sid, s))
            raw_removals.sort(key=lambda item: (item[0], item[1]))
            removals = []
            for _, sid, s in raw_removals[:20]:
                # Touch last_attempt_at to rotate batch fairly on subsequent polls if a subset fails.
                s_updated = dict(s)
                s_updated["last_attempt_at"] = now
                self.wb.store._put(db, SAMPLE_KIND, sid, s_updated)
                removals.append({
                    "sample_id": sid,
                    "profile_id": s["profile_id"],
                    "sample_version": int(s.get("version", 1)),
                    "physical_version": int(s.get("physical_version", 1)),
                    "model_generation": s.get("model_generation"),
                })

            cohort = self._load_active_cohort(db, project_id, owner["id"])
            analyses = []
            active_analysis_job_id = None
            active_claim_token = None
            active_live_sessions: dict[str, dict] = {}
            if settings["enabled"]:
                for mid, mstate in _active_meetings_by_project(db, project_id):
                    if mstate.get("owner_id") != owner["id"]:
                        continue
                    mstate = self._ensure_schema_v3(db, mstate, persist=False)
                    if not mstate.get("enabled"):
                        continue
                    job = mstate.get("analysis_job") or {}
                    if job.get("state") == "queued" and job.get("job_id"):
                        analyses.append({"job_id": job["job_id"], "meeting_id": mid})
                    elif job.get("state") == "running" and job.get("job_id"):
                        # Renew short 45s lease via fast-lane heartbeat if claim_token matches!
                        if (
                            heartbeat_job_id
                            and heartbeat_claim_token
                            and job.get("job_id") == heartbeat_job_id
                            and hmac.compare_digest(str(job.get("claim_token") or ""), heartbeat_claim_token)
                        ):
                            job["lease_expires_at"] = now + RUNNING_LEASE_SECONDS
                            job["updated_at"] = now
                            mstate["analysis_job"] = job
                            self.wb.store._put(db, MEETING_KIND, mid, mstate)
                        active_analysis_job_id = job["job_id"]
                        active_claim_token = job.get("claim_token")
                    session = mstate.get("active_live_session") or {}
                    valid_sess = self._valid_session(mstate, settings, session.get("capture_epoch")) if session else None
                    if valid_sess:
                        mdigest, _ = self._digest_from_cohort(
                            cohort, settings, include_meeting_gen=True, mstate=mstate,
                        )
                        live_gen_val = int(valid_sess.get("live_gen") or mstate.get("live_gen") or 1)
                        active_live_sessions[mid] = {
                            "session_id": mstate["active_live_session"].get("session_id"),
                            "match_enabled": bool(settings["live_suggestions_enabled"] and mstate.get("match_enabled", True)),
                            "match_snapshot_digest": mdigest,
                            "anchored_groups": self._anchored_raw_by_source(
                                mstate, settings, live_gen_val, db=db, live_overlays_loaded=False,
                            ),
                        }

            global_digest, _ = self._digest_from_cohort(
                cohort, settings, include_meeting_gen=True, mstate=None,
            )
            v_digest, v_samples = self._digest_from_cohort(
                cohort, settings, include_meeting_gen=False,
            )
            cached_health = self._vault_health.get((project_id, owner["id"])) or {}
            cached_v_digest = cached_health.get("vault_cohort_digest")
            cached_status = cached_health.get("status")
            payload_out = {
                "project_id": project_id,
                "owner_id": owner["id"],
                "feature_enabled": settings["enabled"],
                "live_suggestions_enabled": settings["live_suggestions_enabled"],
                "match_auth_generation": settings["match_auth_generation"],
                "match_snapshot_digest": global_digest,
                "vault_cohort_digest": v_digest,
                "reported_vault_cohort_digest": cached_v_digest,
                "active_analysis_job_id": active_analysis_job_id,
                "active_claim_token": active_claim_token,
                "active_live_sessions": active_live_sessions,
                "removals": removals,
                "enrollments": enrollments[:10],
                "analyses": analyses[:5],
            }
            if v_digest is not None and (bool(enrollments) or v_digest != cached_v_digest or cached_status != "ready"):
                payload_out["active_samples"] = list(v_samples)
            return payload_out

    def heartbeat_analysis(self, actor: dict, job_id: str, req: NativeAnalyzeHeartbeat) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            settings = self._settings_in(db)
            require(settings["enabled"], "本机发言人识别已关闭", 409)
            now = self.now()
            self._sweep_stale_analysis_jobs_in(db, agent["project_id"])
            rows = db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_voice_local_meeting'
                     AND json_extract(data, '$.project_id')=?
                     AND json_extract(data, '$.analysis_job.job_id') IS NOT NULL
                     AND json_extract(data, '$.analysis_job.job_id')=?""",
                (agent["project_id"], job_id),
            ).fetchall()
            for mid, raw_state in rows:
                mstate = json.loads(raw_state)
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id and job.get("state") == "running":
                    require(mstate.get("enabled"), "本场发言人识别已关闭", 409)
                    require(
                        hmac.compare_digest(str(job.get("claim_token") or ""), req.claim_token),
                        "任务租约令牌不匹配",
                        409,
                    )
                    job["lease_expires_at"] = now + RUNNING_LEASE_SECONDS
                    job["updated_at"] = now
                    mstate["analysis_job"] = job
                    self.wb.store._put(db, MEETING_KIND, mid, mstate)
                    return {"ok": True, "lease_expires_at": job["lease_expires_at"]}
            require(False, "分析任务不存在或已结束", 404)

    def sample_activation_status(self, actor: dict, sample_id: str, sample_version: int) -> dict:
        """Resolve a lost activation response without changing or removing an accepted template."""
        with self.wb.store.read_transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            sample = _get(db, SAMPLE_KIND, sample_id)
            if (not owner or not sample or sample.get("project_id") != agent["project_id"]
                    or sample.get("owner_id") != owner["id"] or sample.get("expires_at", 0) <= self.now()):
                return {"state": "inactive"}
            if sample.get("state") == "active" and sample.get("version") == sample_version + 1:
                return {"state": "active"}
            if (sample.get("state") == "waiting_vault" and sample.get("version") == sample_version
                    and self._pending_enrollment_valid(db, sample, self._settings_in(db), owner)):
                return {"state": "pending"}
            return {"state": "inactive"}

    def sample_receipt(self, actor: dict, sid: str, req: NativeSampleReceipt) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            sample = _get(db, SAMPLE_KIND, sid)
            require(sample and sample.get("project_id") == agent["project_id"], UNAVAILABLE, 404)
            require(int(sample.get("version", 1)) == req.sample_version, "样本版本已变化", 409)
            bump_auth = False
            if req.outcome in {"removed", "unallocated"}:
                require(sample.get("state") == "cleanup_pending", "样本状态不符", 409)
                sample = {
                    "project_id": sample["project_id"],
                    "owner_id": sample["owner_id"],
                    "profile_id": sample["profile_id"],
                    **({"meeting_id": sample["meeting_id"]} if "meeting_id" in sample else {}),
                    "version": req.sample_version + 1,
                    "state": "removed",
                }
            elif req.outcome == "active":
                require(sample.get("state") == "waiting_vault" and req.model_generation, "样本状态或模型标识不符", 409)
                settings = self._settings_in(db)
                owner = self._project_owner(db, agent["project_id"])
                if sample.get("automatic"):
                    require(req.model_generation.upper() == DEFAULT_MODEL_GENERATION
                            and 2000 <= (req.voiced_ms or 0) <= sample["end_ms"] - sample["start_ms"],
                            "模型或有效人声不符", 409)
                if not sample.get("await_file") and self._pending_enrollment_valid(db, sample, settings, owner):
                    if sample.get("automatic"):
                        if not sample["profile_version"]:
                            self.wb.store._put(db, PROFILE_KIND, sample["profile_id"], {
                                "project_id": owner["project_id"], "owner_id": owner["id"],
                                "display_name": sample["requested_name"], "version": 1,
                                "state": "active", "created_at": self.now(), "updated_at": self.now(),
                            })
                        sample.pop("choices", None)
                    sample["state"] = "active"
                    sample["model_generation"] = req.model_generation.upper()
                    if req.voiced_ms is not None:
                        sample["voiced_ms"] = req.voiced_ms
                    sample["error"] = None
                    sample["version"] = req.sample_version + 1
                    bump_auth = True
                else:
                    self._freeze_sample(db, sid, sample)
                    sample = _get(db, SAMPLE_KIND, sid)
            elif req.outcome in {"await_file", "unsuitable"}:
                require(sample.get("automatic") and sample["state"] == "waiting_vault", "样本状态不符", 409)
                if req.outcome == "await_file" and not sample.get("live_capture"):
                    # A close event already rebound this exact cut. Keep the vault
                    # version stable for in-flight writes and ignore late misses.
                    return {"sample_id": sid, "state": sample["state"]}
                if req.outcome == "await_file":
                    sample.update(await_file=True, live_capture=None)
                elif req.outcome == "unsuitable" and sample["choices"]:
                    meeting = _get(db, "wb_meeting", sample["meeting_id"])
                    state = _get(db, MEETING_KIND, sample["meeting_id"])
                    segments = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
                    sample["choices"] = [c for c in sample["choices"] if c["segment_id"] in segments]
                    if sample["choices"]:
                        self._select_voice_window(sample, meeting, state, self._settings_in(db), segments)
                    else:
                        sample.update(state="failed", error="原话已撤回")
                else:
                    sample.update(state="failed", error="所选发言没有合适的单人原话")
                sample["version"] += 1
                sample["physical_version"] = sample["version"]
            elif req.outcome == "failed":
                require(sample.get("state") == "waiting_vault", "样本状态不符", 409)
                sample["state"] = "failed"
                err_msg = req.error or "声纹提取失败"
                if req.conflict_profile_id:
                    other = _get(db, PROFILE_KIND, req.conflict_profile_id)
                    if (
                        other
                        and other.get("project_id") == agent["project_id"]
                        and other.get("owner_id") == sample.get("owner_id")
                        and other.get("state") != "forgotten"
                    ):
                        err_msg = (
                            f"该片段声纹与已存档案「{other['display_name']}」高度重合，继续保存会导致实时识别因歧义隐去；"
                            "请改用「补充到已有档案」或重选单人独立原话。"
                        )
                    else:
                        err_msg = "该片段声纹与另一已存声纹档案高度重合，请核对档案列表后重试。"
                sample["error"] = err_msg
                sample["version"] = req.sample_version + 1
            if sample["state"] != "cleanup_pending":
                self.wb.store._put(db, SAMPLE_KIND, sid, sample)
            if bump_auth:
                self._bump_match_auth_generation(db)
        # A conflict must not roll back the cleanup request for the native vault.
        require(sample["state"] != "cleanup_pending", "该样本的授权或原音已变化，已取消登记", 409,
                code="speaker_state_conflict")
        return {"sample_id": sid, "state": sample["state"]}

    @staticmethod
    def _manifest_digest_v1(expected):
        return _sha256_json({sid: [row["basis"], row["acoustic_revision"], row["source"], row["audio_identity"]]
                             for sid, row in expected.items()})

    @staticmethod
    def _manifest_digest(expected):
        return "v2:" + _sha256_json({
            sid: [row["basis"], row["acoustic_revision"], row["source"], list(row["audio_identity"][1:4])]
            for sid, row in expected.items()
        })

    def _verify_analysis_scope(self, db, meeting, state, settings, expected):
        job = state["analysis_job"]
        history, token = self._analysis_scope(meeting, state, settings, self._meeting_segments(db, meeting))
        saved_manifest = job.get("audio_manifest")
        expected_manifest = (
            self._manifest_digest(expected)
            if isinstance(saved_manifest, str) and saved_manifest.startswith("v2:")
            else self._manifest_digest_v1(expected)
        )
        require(job.get("consent_token") == token and (not history or job.get("include_history"))
                and saved_manifest == expected_manifest,
                "录音或识别范围已变化，请重新核对后再分析", 409, code="speaker_scope_changed")

    def _stale_analysis_in(self, db, state):
        job = state["analysis_job"]
        message = "录音或识别范围已变化，请重新核对后再分析"
        state["analysis_job"] = {
            "job_id": job["job_id"], "state": "failed", "error": message,
            "updated_at": self.now(), "attempt": job.get("attempt", 1),
        }
        state["version"] += 1
        self.wb.store._put(db, MEETING_KIND, state["meeting_id"], state)
        return {"ok": False, "state": "failed", "code": "speaker_scope_changed", "error": message}

    def claim_analysis(self, actor: dict, job_id: str) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            self._sweep_expired_samples(db, agent["project_id"])
            self._sweep_stale_analysis_jobs_in(db, agent["project_id"])
            settings = self._settings_in(db)
            require(settings["enabled"], "本机发言人识别已关闭", 409)

            target_mid = None
            target_state = None
            rows = db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_voice_local_meeting'
                     AND json_extract(data, '$.project_id')=?
                     AND json_extract(data, '$.analysis_job.job_id') IS NOT NULL
                     AND json_extract(data, '$.analysis_job.job_id')=?""",
                (agent["project_id"], job_id),
            ).fetchall()
            for mid, raw_state in rows:
                mstate = json.loads(raw_state)
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id and job.get("state") == "queued":
                    target_mid = mid
                    target_state = self._ensure_schema_v3(db, mstate, persist=False)
                    break
            require(target_mid and target_state, "找不到待分析任务", 404)
            require(target_state.get("enabled"), "本场发言人识别已关闭", 409)
            meeting = self._meeting(db, agent["project_id"], target_mid)
            try:
                tracks_wire, expected_segments, total_duration_s = self._build_analysis_manifest(db, meeting)
                self._verify_analysis_scope(db, meeting, target_state, settings, expected_segments)
            except LiveError:
                return self._stale_analysis_in(db, target_state)

            now = self.now()
            claim_token = secrets.token_hex(16)
            cohort = self._load_active_cohort(db, agent["project_id"], owner["id"])
            match_digest, active_samples = self._digest_from_cohort(
                cohort, settings, include_meeting_gen=True, mstate=target_state,
            )
            v_digest, _ = self._digest_from_cohort(cohort, settings, include_meeting_gen=False)
            effective_match_enabled = bool(
                settings["live_suggestions_enabled"] and target_state.get("match_enabled", True) and match_digest is not None
            )

            job = dict(target_state["analysis_job"])
            job["state"] = "running"
            job["claim_token"] = claim_token
            job["claimed_at"] = now
            job["updated_at"] = now
            job["lease_expires_at"] = now + RUNNING_LEASE_SECONDS
            job["expected_segments"] = expected_segments
            job["match_snapshot_digest"] = match_digest
            target_state["analysis_job"] = job
            self.wb.store._put(db, MEETING_KIND, target_mid, target_state)

            # Export per-segment rejected profile lists so native matcher respects span-inherited rejections (G5).
            all_segs = self._meeting_segments(db, meeting)
            segs_by_id = {s["segment_id"]: s for s in all_segs}
            rejection_index = self._build_rejection_index(target_state)
            rejected_by_segment: dict[str, list[str]] = {}
            if rejection_index:
                for sid in expected_segments:
                    rej = sorted(
                        self._rejected_profiles_for_members(
                            target_state, [sid], segs_by_id, rejection_index=rejection_index,
                        )
                    )
                    if rej:
                        rejected_by_segment[sid] = rej

            timeout_hint_s = max(300, min(1800, int(total_duration_s * 0.5) if total_duration_s > 0 else 300))
            return {
                "job_id": job_id,
                "claim_token": claim_token,
                "meeting_id": target_mid,
                "match_enabled": effective_match_enabled,
                "match_snapshot_digest": match_digest,
                "vault_cohort_digest": v_digest,
                "timeout_seconds": timeout_hint_s,
                "lease_seconds": int(RUNNING_LEASE_SECONDS),
                "tracks": tracks_wire,
                "active_samples": list(active_samples) if effective_match_enabled else [],
                "rejected_by_segment": rejected_by_segment,
            }

    def complete_analysis(self, actor: dict, job_id: str, req: NativeAnalyzeComplete) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            self._sweep_expired_samples(db, agent["project_id"])
            settings = self._settings_in(db)

            target_mid = None
            target_state = None
            rows = db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_voice_local_meeting'
                     AND json_extract(data, '$.project_id')=?
                     AND json_extract(data, '$.analysis_job.job_id') IS NOT NULL
                     AND json_extract(data, '$.analysis_job.job_id')=?""",
                (agent["project_id"], job_id),
            ).fetchall()
            fallback_row = None
            for mid, raw_state in rows:
                mstate = json.loads(raw_state)
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id and job.get("state") in {"queued", "running"}:
                    target_mid = mid
                    target_state = self._ensure_schema_v3(db, mstate, persist=False)
                    break
                if fallback_row is None and job.get("job_id") == job_id:
                    fallback_row = (mid, mstate)
            if target_mid is None and fallback_row is not None:
                target_mid = fallback_row[0]
                target_state = self._ensure_schema_v3(db, fallback_row[1], persist=False)
            require(target_mid and target_state, "分析任务不存在或已结束", 404)
            job = target_state.get("analysis_job") or {}

            # Idempotent retry of an already-completed claim_token returns 200 without degrading!
            if (
                req.ok
                and job.get("state") == "completed"
                and req.claim_token
                and job.get("completed_claim_token")
                and hmac.compare_digest(str(job["completed_claim_token"]), req.claim_token)
            ):
                return {"ok": True, "state": "completed"}

            # Sweep expiration before accepting completion.
            now = self.now()
            expired, exp_msg = self._is_job_expired(job, now)
            if expired:
                target_state["analysis_job"] = {
                    "job_id": job_id,
                    "state": "failed",
                    "updated_at": now,
                    "attempt": int(job.get("attempt", 1)),
                    "error": exp_msg,
                }
                target_state["version"] = int(target_state.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
                require(False, exp_msg or "分析任务租约已过期", 409)

            require(job.get("state") in {"queued", "running"}, "分析任务不存在或已结束", 409)
            if job.get("state") == "running":
                expected_tok = str(job.get("claim_token") or "")
                require(
                    bool(req.claim_token and expected_tok and hmac.compare_digest(expected_tok, req.claim_token)),
                    "分析任务租约令牌不匹配",
                    409,
                )

            # Respect master/meeting disable: discard late results without writing segments/suggestions (R06).
            if not settings["enabled"] or not target_state.get("enabled"):
                target_state["analysis_job"] = {"state": "idle"}
                target_state["group_suggestions"] = {}
                self._scrub_undo_suggestions_in(db, target_state, None)
                target_state["version"] = int(target_state.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
                return {"ok": False, "state": "idle"}

            diag = req.diagnostics.model_dump(exclude_none=True) if req.diagnostics else None

            if not req.ok:
                target_state["analysis_job"] = {
                    "job_id": job_id,
                    "state": "failed",
                    "updated_at": now,
                    "attempt": int(job.get("attempt", 1)),
                    "diagnostics": diag,
                    "error": req.error or "本机发言人分析失败",
                }
                target_state["version"] = int(target_state.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
                return {"ok": True, "state": "failed"}

            # Completeness & track integrity validation (G6 / R02): zero duplicates, zero omissions, exact track.
            expected_segments = job.get("expected_segments") or {}
            require(bool(expected_segments), "分析任务缺少期望段落清单", 409)
            seen_ids: set[str] = set()
            for row in req.segments:
                require(row.segment_id not in seen_ids, "分析结果包含重复段落编号", 400)
                seen_ids.add(row.segment_id)
                exp = expected_segments.get(row.segment_id)
                require(exp is not None, "分析结果包含未领取的额外段落", 400)
                require(row.source == exp["source"], "分析结果音源与领取清单不一致", 400)
                if row.epoch is not None:
                    require(row.epoch == exp["epoch"], "分析结果录音轮次与领取清单不一致", 400)
            require(
                seen_ids == set(expected_segments.keys()),
                "分析结果不完整，已保留原有分人结果",
                400,
            )

            meeting = self._meeting(db, agent["project_id"], target_mid)
            try:
                _, current_manifest, _ = self._build_analysis_manifest(db, meeting)
                self._verify_analysis_scope(db, meeting, target_state, settings, current_manifest)
            except LiveError:
                return self._stale_analysis_in(db, target_state)
            self._merge_live_overlays_into(db, target_state)
            current_segs = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
            self._reconcile_segment_basis(target_state, current_segs)

            # A pending legacy name follows only the original unhandled rows, never the new cluster.
            for sid, info in target_state["segments"].items():
                ov = target_state["segment_overrides"].get(sid) or {}
                group = ov.get("manual_group") or info.get("group")
                old = target_state["legacy_review_groups"].get(group)
                if (old and info.get("quality") != "overlap" and not ov.get("cleared")
                        and not ov.get("display_name") and sid not in target_state["confirmed_segments"]
                        and group not in target_state["group_labels"]):
                    target_state["legacy_review_segments"].setdefault(sid, dict(old))

            # Increment analysis_gen so offline group IDs never collide with prior runs or live groups (R04).
            next_gen = int(target_state.get("analysis_gen", 0)) + 1
            target_state["analysis_gen"] = next_gen
            self._clear_undo_in(db, target_state)
            target_state.pop("last_reconciled_watermark", None)
            db.execute(
                "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
                (LIVE_SEG_KIND, target_mid + ":", target_mid + ";"),
            )
            raw_to_namespaced: dict[str, str] = {}

            merged_seg_map = dict(target_state["segments"])
            for row in req.segments:
                cur_s = current_segs.get(row.segment_id)
                exp = expected_segments[row.segment_id]
                ns_group = None
                if row.group:
                    ns_group = raw_to_namespaced.setdefault(row.group, f"A_{next_gen}_{row.group}")
                merged_seg_map[row.segment_id] = {
                    "analysis_gen": next_gen,
                    "quality": row.quality,
                    "group": ns_group,
                    "voiced_ms": row.voiced_ms,
                    "source": row.source,
                    "epoch": exp["epoch"],
                    "original_source": cur_s["source"],
                    "capture_epoch": cur_s["capture_epoch"],
                    "audio_start_ms": cur_s["audio_start_ms"],
                    "audio_end_ms": cur_s["audio_end_ms"],
                    "basis": exp["basis"],
                    "acoustic_revision": exp["acoustic_revision"],
                    "audio_identity": exp["audio_identity"],
                    **({"enroll_eligible": row.enroll_eligible} if row.enroll_eligible is not None else {}),
                }

            target_state["segments"] = merged_seg_map
            valid_groups = {info.get("group") for info in merged_seg_map.values() if info.get("group")}

            self._prune_groups(target_state)
            cleaned_overrides = target_state["segment_overrides"]

            # Rebuild group_labels ONLY for still-valid groups + carry over previewed confirmed_segments
            # cleanly without promoting unconfirmed utterances (G1).
            old_labels = target_state.get("group_labels") or {}
            new_labels = {gid: lbl for gid, lbl in old_labels.items() if gid in valid_groups}
            confirmed_segs = target_state.get("confirmed_segments") or {}
            profiles_by_id = {
                pid: p for pid, p in _all_by_project(db, PROFILE_KIND, agent["project_id"])
                if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
            }

            def _identity_tuple(conf_entry: dict) -> tuple[str | None, str]:
                pid = conf_entry.get("profile_id")
                prof = profiles_by_id.get(pid or "")
                if prof:
                    return pid, prof["display_name"]
                return None, conf_entry["display_name"]

            members_by_new_group: dict[str, list[str]] = {}
            for sid, info in merged_seg_map.items():
                gid = (cleaned_overrides.get(sid) or {}).get("manual_group") or info.get("group")
                if gid:
                    members_by_new_group.setdefault(gid, []).append(sid)

            for gid in raw_to_namespaced.values():
                members = members_by_new_group.get(gid) or []
                if not members:
                    continue
                identities: set[tuple[str | None, str]] = set()
                confirmed_member_count = 0
                for sid in members:
                    ov = cleaned_overrides.get(sid) or {}
                    if ov.get("cleared"):
                        continue
                    if ov.get("display_name"):
                        identities.add(_identity_tuple(ov))
                        confirmed_member_count += 1
                    elif sid in confirmed_segs:
                        identities.add(_identity_tuple(confirmed_segs[sid]))
                        confirmed_member_count += 1
                if len(identities) == 1:
                    only_pid, only_name = next(iter(identities))
                    new_labels[gid] = {
                        "display_name": only_name,
                        "confirmed": (confirmed_member_count == len(members)),
                        "profile_id": only_pid,
                    }
            target_state["group_labels"] = new_labels

            # Graceful suggestion degradation on digest mismatch: ALWAYS commit anonymous segments (G4)!
            cohort = self._load_active_cohort(db, agent["project_id"], owner["id"])
            current_digest, active_samples = self._digest_from_cohort(
                cohort, settings, include_meeting_gen=True, mstate=target_state,
            )
            eligible_pids = {s["profile_id"] for s in active_samples}
            digest_matches = bool(
                current_digest is not None
                and req.used_match_snapshot_digest
                and hmac.compare_digest(current_digest, req.used_match_snapshot_digest)
            )
            suggestions: dict[str, dict] = {}
            if digest_matches:
                rejection_index = self._build_rejection_index(target_state)
                for raw_gid, sugg in req.group_suggestions.items():
                    ns_gid = raw_to_namespaced.get(raw_gid)
                    if not ns_gid or ns_gid in new_labels or sugg.profile_id not in eligible_pids:
                        continue
                    rej_pids = self._rejected_profiles_for_members(
                        target_state, members_by_new_group.get(ns_gid) or [], current_segs,
                        rejection_index=rejection_index,
                    )
                    if sugg.profile_id in rej_pids:
                        continue
                    suggestions[ns_gid] = {
                        "profile_id": sugg.profile_id,
                        "confidence_band": sugg.confidence_band,
                        "match_snapshot_digest": current_digest,
                    }
                target_state["suggestions_stale"] = False
            else:
                target_state["suggestions_stale"] = bool(
                    current_digest is not None and (req.group_suggestions or req.used_match_snapshot_digest)
                )
            target_state["group_suggestions"] = suggestions

            self._prune_groups(target_state)

            target_state["analysis_job"] = {
                "job_id": job_id,
                "state": "completed",
                "completed_claim_token": req.claim_token,
                "updated_at": now,
                "attempt": int(job.get("attempt", 1)),
                "segment_count": len(req.segments),
                "diagnostics": diag,
                "error": None,
            }
            target_state["version"] = int(target_state.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
            return {"ok": True, "state": "completed"}

    def _revoke_session(self, state):
        session = state.get("active_live_session") or {}
        grant = (state.get("capture_grants") or {}).get(session.get("capture_epoch"))
        if grant and "finished_at" not in grant:
            grant.update(full=False, interrupted_at=self.now())
        state["active_live_session"] = None

    def _allocate_session(self, db, state, settings, epoch, sources, *, from_start, overlay_sids: set[str] | None = None):
        self._revoke_session(state)
        state["live_gen"] += 1
        sid = f"ls_{state['live_gen']}_{secrets.token_hex(6)}"
        now = self.now()
        grants = state.setdefault("capture_grants", {})
        grant = grants.setdefault(epoch, {
            "full": from_start, "sources": sorted(sources), "started_at": now,
            **_consent_generations(settings, state),
        })
        if not from_start:
            grant.update(full=False, resumed_at=now)
        state["active_live_session"] = {
            "session_id": sid, "capture_epoch": epoch, "live_gen": state["live_gen"], "started_at": now,
            "sources": sorted(sources), **_consent_generations(settings, state),
            "authorized_start_frames": {src: 0 for src in sources} if from_start else {},
        }
        state["version"] += 1
        self._save_meeting_state_in(db, state["meeting_id"], state, overlay_sids)
        return sid

    def register_capture_in(self, db, meeting, epoch, sources):
        """Bind the session inside recording registration. Never load profiles on this path."""
        settings = self._settings_in(db)
        state = _get(db, MEETING_KIND, meeting["id"])
        if (not settings["enabled"] or not state or not state.get("enabled")
                or state.get("project_id") != meeting["project_id"] or meeting.get("mode") == "demo"
                or state.get("schema_version") != SCHEMA_VERSION):
            return {"enabled": False}
        sid = self._allocate_session(db, state, settings, epoch, sources, from_start=True)
        return {"enabled": True, "live_session_id": sid}

    def finish_capture_in(self, db, mid, epoch, result):
        state = _get(db, MEETING_KIND, mid)
        session = (state or {}).get("active_live_session") or {}
        if session.get("capture_epoch") != epoch or "drain_until" in session:
            return
        now = self.now()
        grant = (state.get("capture_grants") or {}).get(epoch)
        if grant:
            grant["finished_at"] = now
            if result not in {"complete", "with_gaps"}:
                grant["full"] = False
        if result in {"complete", "with_gaps"}:
            session["drain_until"] = now + 2.5
        else:
            state["active_live_session"] = None
        self.wb.store._put(db, MEETING_KIND, mid, state)

    def _valid_session(self, state, settings, epoch):
        session = (state or {}).get("active_live_session") or {}
        if (not settings["enabled"] or not state or not state.get("enabled")
                or not session.get("session_id") or session.get("capture_epoch") != epoch
                or session.get("live_gen") != state["live_gen"]
                or any(session.get(k) != v for k, v in _consent_generations(settings, state).items())
                or ("drain_until" in session and self.now() >= session["drain_until"])):
            return None
        return session

    def live_boundary(self, actor, mid, req):
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            self._meeting(db, agent["project_id"], mid)
            state = _get(db, MEETING_KIND, mid)
            session = self._valid_session(state, self._settings_in(db), req.capture_epoch)
            if not session or not hmac.compare_digest(session["session_id"], req.live_session_id):
                return {"accepted": False}
            if req.authorized_start_frames is None:
                self._revoke_session(state)
            else:
                frames = req.authorized_start_frames
                require(set(frames) == set(session["sources"]) and all(n >= 0 for n in frames.values()),
                        "分人起点与采集音轨不一致", 409)
                require(not session["authorized_start_frames"] or session["authorized_start_frames"] == frames,
                        "本轮分人起点已经确定", 409)
                session["authorized_start_frames"] = frames
            self.wb.store._put(db, MEETING_KIND, mid, state)
            return {"accepted": True}

    def _evict_replay_state(self, mid: str) -> None:
        with self._cache_lock:
            old = self._replay_state_cache.pop(mid, None)
            if old is not None:
                self._replay_state_cache_bytes = max(0, self._replay_state_cache_bytes - old[2])

    def _has_active_live_or_job_row(self, db, project_id: str, mid: str) -> bool | None:
        """Fast O(log N) covering probe on idx_spk_active_mtgs; None if index unavailable."""
        try:
            return db.execute(
                """SELECT 1 FROM records INDEXED BY idx_spk_active_mtgs
                   WHERE kind='wb_voice_local_meeting'
                     AND json_extract(data, '$.project_id')=?
                     AND id=?
                     AND (
                         json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                         OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
                     )
                   LIMIT 1""",
                (project_id, mid),
            ).fetchone() is not None
        except sqlite3.OperationalError:
            return None

    def _replay_summary_for_raw(self, mid: str, raw: str) -> dict:
        with self._cache_lock:
            cached = self._replay_state_cache.get(mid)
            if cached is not None and cached[0] == raw:
                self._replay_state_cache.move_to_end(mid)
                return cached[1]
        state = json.loads(raw)
        raw_session = state.get("active_live_session")
        session_copy = None
        if isinstance(raw_session, dict):
            session_copy = dict(raw_session)
            frames = raw_session.get("authorized_start_frames")
            if isinstance(frames, dict):
                session_copy["authorized_start_frames"] = dict(frames)
        seg_stamps = None
        if (
            state.get("enabled")
            and session_copy
            and session_copy.get("session_id")
            and "drain_until" not in session_copy
        ):
            seg_stamps = {
                sid: (
                    info.get("basis") or _segment_basis(info),
                    info.get("acoustic_revision", 0),
                    info.get("analysis_gen"),
                )
                for sid, info in (state.get("segments") or {}).items()
                if isinstance(info, dict)
            }
        summary = {
            "enabled": bool(state.get("enabled")),
            "live_gen": state.get("live_gen"),
            "consent_gen": state.get("consent_gen"),
            "active_live_session": session_copy,
            "seg_stamps": seg_stamps,
        }
        raw_bytes = len(raw)
        if raw_bytes <= self._REPLAY_STATE_CACHE_MAX_BYTES:
            with self._cache_lock:
                old = self._replay_state_cache.pop(mid, None)
                if old is not None:
                    self._replay_state_cache_bytes = max(0, self._replay_state_cache_bytes - old[2])
                self._replay_state_cache[mid] = (raw, summary, raw_bytes)
                self._replay_state_cache_bytes += raw_bytes
                self._replay_state_cache.move_to_end(mid)
                while (
                    len(self._replay_state_cache) > self._REPLAY_STATE_CACHE_MAXSIZE
                    or (
                        len(self._replay_state_cache) > 1
                        and self._replay_state_cache_bytes > self._REPLAY_STATE_CACHE_MAX_BYTES
                    )
                ):
                    _, evicted = self._replay_state_cache.popitem(last=False)
                    self._replay_state_cache_bytes = max(0, self._replay_state_cache_bytes - evicted[2])
        return summary

    def needs_replay_in(self, db, meeting, seg):
        basis = _segment_basis(seg)
        if (not basis or seg.get("type") != "transcript.final" or seg.get("retracted")
                or seg.get("transcript_disputed") or seg.get("manually_corrected")):
            return False
        mid = meeting["id"]
        project_id = meeting.get("project_id")
        if project_id:
            active_hit = self._has_active_live_or_job_row(db, project_id, mid)
            if active_hit is False:
                if mid in self._replay_state_cache:
                    self._evict_replay_state(mid)
                return False
        settings = self._settings_in(db)
        if not settings["enabled"]:
            return False
        raw_row = db.execute(
            "SELECT data FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)
        ).fetchone()
        if raw_row is None:
            if mid in self._replay_state_cache:
                self._evict_replay_state(mid)
            return False
        summary = self._replay_summary_for_raw(mid, raw_row[0])
        session = self._valid_session(summary, settings, basis[0])
        if not session or "drain_until" in session:
            return False
        floor = session["authorized_start_frames"].get(basis[1])
        if floor is None or basis[2] * 16 < floor:
            return False
        seg_stamps = summary.get("seg_stamps")
        stamp = seg_stamps.get(seg["segment_id"]) if seg_stamps is not None else None
        if stamp is None or stamp[2] is None:
            live_row = _get(db, LIVE_SEG_KIND, f"{mid}:{seg['segment_id']}")
            if live_row and isinstance(live_row.get("info"), dict):
                live_info = live_row["info"]
                r_basis = live_info.get("basis") or _segment_basis(live_info)
                r_ac_rev = live_info.get("acoustic_revision", 0)
            elif stamp is not None:
                r_basis, r_ac_rev, _ = stamp
            else:
                r_basis, r_ac_rev = None, 0
        else:
            r_basis, r_ac_rev, _ = stamp
        return r_basis != basis or r_ac_rev != seg.get("acoustic_revision", 0)

    def _live_reconcile_watermark(self, db, meeting: dict, mstate: dict, active_sess: dict) -> list | None:
        # A different process can recut audio without changing either count
        # below. Its generation is only comparable during the same boot.
        external = self.wb.store.snapshot_external_version(db)
        if external is None:
            return None
        mid = meeting["id"]
        retracted_cnt = db.execute(
            "SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.retracted'",
            (mid,),
        ).fetchone()[0]
        disputed_cnt = db.execute(
            "SELECT COUNT(*) FROM wb_segment_meta WHERE transcript_disputed=1 AND meeting_id=?",
            (mid,),
        ).fetchone()[0]
        return [
            active_sess.get("session_id"),
            int(active_sess.get("live_gen") or mstate.get("live_gen") or 0),
            int(mstate.get("analysis_gen") or 0),
            active_sess.get("capture_epoch"),
            len(meeting.get("recordings") or ()),
            int(meeting.get("retranscription_generation") or 0),
            int(mstate.get("reconcile_seq") or 0),
            int(retracted_cnt),
            int(disputed_cnt),
            len(mstate.get("rejection_records") or ()),
            self._reconcile_boot,
            external,
        ]

    def reconcile_changed_audio_in(
        self,
        db,
        meeting,
        *,
        segment_id: str | None = None,
        segment: dict | None = None,
    ):
        mid = meeting["id"]
        state = _get(db, MEETING_KIND, mid)
        if not state:
            return
        if segment_id is not None and int(state.get("schema_version", 1)) >= SCHEMA_VERSION:
            if segment is None:
                segment = _get(db, "wb_segment", f"{mid}:{segment_id}")
            session = state.get("active_live_session")
            previous = state.get("last_reconciled_watermark")
            if not session and previous is None:
                # Offline edits need only the affected segment. Leave the
                # watermark empty so a future worker validates every anchor.
                self._reconcile_single_segment_in(db, meeting, state, segment_id, segment)
                return
            watermark = self._live_reconcile_watermark(db, meeting, state, session or {})
            if watermark is not None:
                # The caller has just replaced a final segment. Only this
                # particular retraction may account for a change in the count.
                expected = list(watermark)
                if segment and segment.get("type") == "transcript.retracted":
                    expected[7] -= 1
                if previous == expected:
                    watermark[6] += 1
                    state["last_reconciled_watermark"] = watermark
                    self._reconcile_single_segment_in(db, meeting, state, segment_id, segment)
                    return
        state = self._ensure_schema_v3(db, state, persist=False)
        overlay_sids = self._merge_live_overlays_into(db, state)
        current = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
        changed_groups = self._reconcile_segment_basis(state, current)
        if changed_groups:
            self._scrub_undo_suggestions_in(db, state, changed_groups)
        for sid, sample in _active_samples_by_project(db, meeting["project_id"]):
            if sample.get("meeting_id") != mid or (sample.get("state") != "waiting_vault"
                    and not (sample.get("automatic") and sample["state"] == "active")):
                continue
            seg = current.get(sample.get("segment_id"))
            if (not seg or seg.get("transcript_disputed") or _segment_basis(seg) != sample.get("basis")
                    or seg.get("acoustic_revision", 0) != sample.get("acoustic_revision", 0)):
                self._freeze_sample(db, sid, sample)
        state["reconcile_seq"] = int(state.get("reconcile_seq") or 0) + 1
        state.pop("last_reconciled_watermark", None)
        state["version"] += 1
        self._save_meeting_state_in(db, mid, state, overlay_sids)

    def _reconcile_single_segment_in(
        self,
        db,
        meeting: dict,
        state: dict,
        sid: str,
        segment: dict | None,
    ) -> None:
        mid = meeting["id"]
        active_seg = (
            segment
            if (
                segment is not None
                and segment.get("meeting_id") == mid
                and segment.get("segment_id") == sid
                and segment.get("type") == "transcript.final"
                and not segment.get("retracted")
                and not segment.get("transcript_disputed")
            )
            else None
        )
        cur_basis = _segment_basis(active_seg)
        cur_rev = (active_seg or {}).get("acoustic_revision", 0)

        raw = state["segments"]
        confirmed = state["confirmed_segments"]
        overrides = state["segment_overrides"]
        reviews = state["legacy_review_segments"]

        base_info = raw.get(sid)
        live_row = _get(db, LIVE_SEG_KIND, f"{mid}:{sid}")
        from_overlay = bool(
            live_row
            and isinstance(live_row.get("info"), dict)
            and (base_info is None or base_info.get("analysis_gen") is None)
        )
        info = live_row["info"] if from_overlay else (base_info or {})
        override = overrides.get(sid) or {}
        label = confirmed.get(sid) or {}

        changed_groups: set[str] = set()
        removed_raw = False
        removed_group: str | None = None
        removed_quality: str | None = None
        if info and (
            not cur_basis
            or (info.get("basis") or _segment_basis(info)) != cur_basis
            or info.get("acoustic_revision", 0) != cur_rev
        ):
            removed_raw = True
            removed_group = info.get("group")
            removed_quality = info.get("quality")
            if removed_group:
                changed_groups.add(removed_group)
            if from_overlay:
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (LIVE_SEG_KIND, f"{mid}:{sid}"))
                if base_info is not None and base_info.get("analysis_gen") is None:
                    raw.pop(sid, None)
            else:
                raw.pop(sid, None)

        stale_override = bool(
            override
            and (not cur_basis or override.get("basis") != cur_basis
                 or override.get("acoustic_revision", 0) != cur_rev)
        )
        stale_label = bool(
            label
            and (not cur_basis or label.get("basis") != cur_basis
                 or label.get("acoustic_revision", 0) != cur_rev)
        )
        if stale_override:
            if override.get("manual_group"):
                changed_groups.add(override["manual_group"])
            overrides.pop(sid, None)
        if stale_label:
            confirmed.pop(sid, None)
        if (stale_override and override.get("display_name")) or stale_label:
            old = override if override.get("display_name") else label
            confirmed.pop(sid, None)
            if override.get("display_name"):
                overrides.pop(sid, None)
            reviews[sid] = {
                "display_name": old["display_name"],
                "profile_id": old.get("profile_id"),
                "reason": "audio_window_changed",
            }
            if info.get("group"):
                changed_groups.add(info["group"])

        if changed_groups:
            group_labels = state["group_labels"]
            anchored: set[str] = set()
            if any(g in group_labels for g in changed_groups):
                for csid, cname in confirmed.items():
                    cov = overrides.get(csid) or {}
                    cgrp = cov.get("manual_group")
                    if not cgrp:
                        cbase = raw.get(csid)
                        if cbase is not None and cbase.get("analysis_gen") is not None:
                            cgrp = cbase.get("group")
                        else:
                            clr = _get(db, LIVE_SEG_KIND, f"{mid}:{csid}")
                            if clr and isinstance(clr.get("info"), dict):
                                cgrp = clr["info"].get("group")
                            elif cbase is not None:
                                cgrp = cbase.get("group")
                    clbl = group_labels.get(cgrp)
                    if clbl and not cov.get("cleared") and _same_stored_name(clbl, cname):
                        anchored.add(cgrp)
            for group in changed_groups:
                state["group_suggestions"].pop(group, None)
                if group not in anchored:
                    group_labels.pop(group, None)
            self._scrub_undo_suggestions_in(db, state, changed_groups)

        overlay_sids: set[str] | None = None
        if state.get("legacy_review_groups") and (removed_raw or stale_override or stale_label):
            overlay_sids = self._merge_live_overlays_into(db, state)
            self._prune_groups(state)
        elif (
            removed_raw
            and removed_group
            and removed_quality != "overlap"
            and (
                removed_group in state["group_labels"]
                or removed_group in state["group_suggestions"]
                or any(ov.get("manual_group") == removed_group for ov in overrides.values())
            )
        ):
            still_exists = any(
                v.get("group") == removed_group and v.get("quality") != "overlap"
                for v in raw.values()
            )
            if not still_exists:
                for (lraw,) in db.execute(
                    """SELECT data FROM records
                       WHERE kind='wb_voice_local_live_seg' AND id>=? AND id<?
                         AND json_extract(data,'$.info.group')=?
                         AND coalesce(json_extract(data,'$.info.quality'),'')!='overlap'""",
                    (mid + ":", mid + ";", removed_group),
                ):
                    doc = json.loads(lraw)
                    lsid = doc.get("segment_id")
                    binfo = raw.get(lsid) if lsid else None
                    if binfo is None or binfo.get("analysis_gen") is None:
                        still_exists = True
                        break
            if not still_exists:
                for ov_sid, ov in list(overrides.items()):
                    if ov.get("manual_group") == removed_group:
                        updated_ov = {k: v for k, v in ov.items() if k != "manual_group"}
                        if updated_ov.get("cleared") or updated_ov.get("display_name"):
                            overrides[ov_sid] = updated_ov
                        else:
                            del overrides[ov_sid]
                state["group_labels"].pop(removed_group, None)
                state["group_suggestions"].pop(removed_group, None)

        waiting_rows = db.execute(
            """SELECT id, data FROM records
               WHERE kind='wb_voice_local_sample'
                 AND json_extract(data, '$.project_id')=?
                 AND (json_extract(data, '$.state')='waiting_vault'
                      OR (json_extract(data, '$.state')='active' AND json_extract(data, '$.automatic')=1))
                 AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')""",
            (meeting["project_id"],),
        ).fetchall()
        for sample_id, raw_sample in waiting_rows:
            sample = json.loads(raw_sample)
            if sample.get("meeting_id") != mid:
                continue
            sample_sid = sample.get("segment_id")
            if sample_sid == sid:
                seg = active_seg
            else:
                other = _get(db, "wb_segment", f"{mid}:{sample_sid}") if sample_sid else None
                seg = (
                    other
                    if (
                        other is not None
                        and other.get("meeting_id") == mid
                        and other.get("segment_id") == sample_sid
                        and other.get("type") == "transcript.final"
                        and not other.get("retracted")
                        and not other.get("transcript_disputed")
                    )
                    else None
                )
            if (not seg or seg.get("transcript_disputed") or _segment_basis(seg) != sample.get("basis")
                    or seg.get("acoustic_revision", 0) != sample.get("acoustic_revision", 0)):
                self._freeze_sample(db, sample_id, sample)

        state["reconcile_seq"] = int(state.get("reconcile_seq") or 0) + 1
        state["version"] += 1
        if overlay_sids is not None:
            self._save_meeting_state_in(db, mid, state, overlay_sids)
        else:
            self.wb.store._put(db, MEETING_KIND, mid, state)

    def live_config(
        self,
        actor: dict,
        mid: str,
        *,
        allocate_session: bool = False,
        capture_epoch: str | None = None,
    ) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            self._sweep_expired_samples(db, agent["project_id"])
            settings = self._settings_in(db)
            if not settings["enabled"]:
                return {"enabled": False}
            meeting = self._meeting(db, agent["project_id"], mid)
            # Never retroactively auto-enable historical meetings on live_config read (R11 / 1558 L84)!
            overlay_sids: set[str] = set()
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, overlay_sids_out=overlay_sids)
            if not mstate.get("enabled"):
                return {"enabled": False}

            if allocate_session:
                epoch = (meeting.get("capture_epochs") or {}).get(capture_epoch)
                sources = [r["source"] for r in meeting.get("recordings", [])
                           if r.get("epoch") == capture_epoch and r.get("source") in {"microphone", "system"}]
                if (not capture_epoch or meeting.get("state") != "active" or not sources
                        or not epoch or epoch.get("state") != "recording"):
                    return {"enabled": False}
                self._allocate_session(
                    db, mstate, settings, capture_epoch, sources, from_start=False, overlay_sids=overlay_sids,
                )
            active = self._valid_session(mstate, settings, capture_epoch)
            if not active:
                return {"enabled": False}
            session_id = active["session_id"]
            live_gen = active["live_gen"]

            cohort = self._load_active_cohort(db, agent["project_id"], owner["id"])
            match_digest, active_samples = self._digest_from_cohort(
                cohort, settings, include_meeting_gen=True, mstate=mstate,
            )
            v_digest, _ = self._digest_from_cohort(cohort, settings, include_meeting_gen=False)
            effective_match = bool(
                settings["live_suggestions_enabled"] and mstate.get("match_enabled", True) and match_digest is not None
            )
            live_gen_int = int(live_gen or mstate.get("live_gen") or 1)
            return {
                "enabled": True,
                "project_id": agent["project_id"],
                "owner_id": owner["id"],
                "live_session_id": session_id,
                "live_gen": live_gen,
                "match_enabled": effective_match,
                "match_snapshot_digest": match_digest,
                "vault_cohort_digest": v_digest,
                "anchored_groups": self._anchored_raw_by_source(mstate, settings, live_gen_int, db=db),
                "active_samples": list(active_samples) if effective_match else [],
            }

    def ingest_live_segment(self, actor: dict, mid: str, req: NativeLiveSegment) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            self._sweep_expired_samples(db, agent["project_id"])
            settings = self._settings_in(db)
            if not settings["enabled"]:
                return {"accepted": False}
            meeting = self._meeting(db, agent["project_id"], mid)
            epochs = meeting.get("capture_epochs") or {}
            if epochs and req.capture_epoch not in epochs:
                return {"accepted": False}
            sources = (epochs.get(req.capture_epoch) or {}).get("sources")
            if sources is not None and req.source not in sources:
                return {"accepted": False}

            # Verify canonical wb_segment exists, is final, not retracted/disputed, and matches track & bounds (F01 / G1).
            wb_seg = _get(db, "wb_segment", f"{mid}:{req.segment_id}")
            incoming_basis = _segment_basis(wb_seg)
            if (
                not wb_seg
                or wb_seg.get("meeting_id") != mid
                or wb_seg.get("segment_id") != req.segment_id
                or wb_seg.get("type") != "transcript.final"
                or wb_seg.get("retracted")
                or wb_seg.get("transcript_disputed")
                or incoming_basis != [req.capture_epoch, req.source, req.audio_start_ms, req.audio_end_ms]
            ):
                return {"accepted": False}
            current_revision = int(wb_seg.get("revision") or 0)
            if req.revision > current_revision:
                return {"accepted": False}

            # Load compact meeting state WITHOUT deserializing all live overlays on the fast path.
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, include_live_overlays=False)
            if not mstate.get("enabled"):
                return {"accepted": False}

            active_sess = self._valid_session(mstate, settings, req.capture_epoch)
            if not active_sess or not hmac.compare_digest(req.live_session_id, active_sess["session_id"]):
                return {"accepted": False}
            floor = active_sess["authorized_start_frames"].get(req.source)
            if floor is None or req.audio_start_ms * 16 < floor:
                return {"accepted": False}
            if req.revision < current_revision:
                first_revision = wb_seg.get("acoustic_revision")
                if first_revision:
                    if req.revision < first_revision:
                        return {"accepted": False}
                elif self._original_windows(db, mid).get(req.segment_id) != incoming_basis:
                    return {"accepted": False}

            # O(1) lookup for the single incoming segment & reconcile watermark check.
            incoming_acoustic_rev = wb_seg.get("acoustic_revision", 0)
            live_row = _get(db, LIVE_SEG_KIND, f"{mid}:{req.segment_id}")
            base_existing = (mstate.get("segments") or {}).get(req.segment_id)
            existing = (
                live_row["info"]
                if (live_row and isinstance(live_row.get("info"), dict)
                    and (base_existing is None or base_existing.get("analysis_gen") is None))
                else base_existing
            )
            existing_conf = (mstate.get("confirmed_segments") or {}).get(req.segment_id)
            existing_ov = (mstate.get("segment_overrides") or {}).get(req.segment_id)
            seg_self_stale = bool(
                (existing and ((existing.get("basis") or _segment_basis(existing)) != incoming_basis
                               or existing.get("acoustic_revision", 0) != incoming_acoustic_rev))
                or (existing_conf and (existing_conf.get("basis") != incoming_basis
                                       or existing_conf.get("acoustic_revision", 0) != incoming_acoustic_rev))
                or (existing_ov and (existing_ov.get("basis") != incoming_basis
                                     or existing_ov.get("acoustic_revision", 0) != incoming_acoustic_rev))
            )

            watermark = self._live_reconcile_watermark(db, meeting, mstate, active_sess)
            needs_full_reconcile = watermark is None or mstate.get("last_reconciled_watermark") != watermark or seg_self_stale
            overlays_loaded = False
            overlay_sids: set[str] = set()
            segs_by_id: dict[str, dict] | None = None

            def _ensure_overlays_loaded() -> None:
                nonlocal overlays_loaded
                if not overlays_loaded:
                    overlay_sids.update(self._merge_live_overlays_into(db, mstate))
                    overlays_loaded = True

            def _ensure_segs_by_id() -> dict[str, dict]:
                nonlocal segs_by_id
                if segs_by_id is None:
                    segs_by_id = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
                return segs_by_id

            pending_offload_sids: list[str] = []
            pending_reconcile_scrub_groups: set[str] = set()
            if needs_full_reconcile:
                _ensure_overlays_loaded()
                # Identify legacy large live-only base segments to offload, deferring DB
                # writes to LIVE_SEG_KIND / UNDO_KIND until all early-return checks pass.
                base_only_live = [
                    sid for sid, info in mstate["segments"].items()
                    if sid not in overlay_sids and info.get("analysis_gen") is None
                ]
                if len(base_only_live) >= 64:
                    pending_offload_sids = base_only_live
                changed_groups = self._reconcile_segment_basis(mstate, _ensure_segs_by_id())
                if changed_groups:
                    pending_reconcile_scrub_groups = set(changed_groups)
                if watermark is None:
                    mstate.pop("last_reconciled_watermark", None)
                else:
                    mstate["last_reconciled_watermark"] = watermark
                existing = (mstate.get("segments") or {}).get(req.segment_id)

            # Reconciliation above removed stale windows. For a matching window,
            # completed offline analysis supersedes all pending live results.
            if existing and existing.get("analysis_gen") is not None:
                return {"accepted": False}
            # Never downgrade a real-time classification when retrying a missing result.
            if (
                existing
                and existing.get("quality") in {"speech", "overlap"}
                and req.quality == "unresolved"
                and existing.get("audio_start_ms") == wb_seg.get("audio_start_ms")
                and existing.get("audio_end_ms") == wb_seg.get("audio_end_ms")
            ):
                return {"accepted": False}

            prev_group = existing.get("group") if existing else None
            prev_quality = existing.get("quality") if existing else None

            # Namespace live group by session generation L{live_gen}_{m|s}_{raw} so same-epoch restart never collides (G1).
            live_gen = int(active_sess.get("live_gen") or mstate.get("live_gen") or 1)
            track_prefix = "m" if req.source == "microphone" else "s"
            ns_group = None
            if req.group:
                if req.group.startswith(f"L{live_gen}_"):
                    if not req.group.startswith(f"L{live_gen}_{track_prefix}_"):
                        return {"accepted": False}
                    ns_group = req.group
                else:
                    clean_raw = req.group
                    if clean_raw.startswith(("m_", "s_")):
                        if not clean_raw.startswith(f"{track_prefix}_"):
                            return {"accepted": False}
                        clean_raw = clean_raw[2:]
                    ns_group = f"L{live_gen}_{track_prefix}_{clean_raw}"

            # All early-return checks passed — now flush deferred reconcile DB writes.
            if pending_offload_sids:
                for sid in pending_offload_sids:
                    if sid in mstate["segments"]:
                        self.wb.store._put(
                            db, LIVE_SEG_KIND, f"{mid}:{sid}",
                            {"meeting_id": mid, "segment_id": sid, "info": mstate["segments"][sid]},
                        )
                        overlay_sids.add(sid)
            if pending_reconcile_scrub_groups:
                self._scrub_undo_suggestions_in(db, mstate, pending_reconcile_scrub_groups)

            def _pop_group_suggestion_everywhere(gid_to_pop: str) -> None:
                mstate["group_suggestions"].pop(gid_to_pop, None)
                self._scrub_undo_suggestions_in(db, mstate, {gid_to_pop})

            ns_prefix = f"L{live_gen}_{track_prefix}_"
            undo_entries_cache: list[dict] | None = None

            def _get_undo_entries() -> list[dict]:
                nonlocal undo_entries_cache
                if undo_entries_cache is None:
                    undo_entries_cache = self._load_undo_entries(db, mstate) if _can_undo(settings, mstate) else []
                return undo_entries_cache

            applied_merged_groups: list[str] = []
            skipped_anchored_merge = False
            if ns_group and req.merged_groups:
                _ensure_overlays_loaded()
                anchored_set = self._anchored_live_groups(
                    mstate, settings, live_gen, track_prefix,
                    db=db, undo_entries=_get_undo_entries(), live_overlays_loaded=True,
                )
                rej_index = self._build_rejection_index(mstate) if mstate.get("rejection_records") else {}
                seen_old: set[str] = set()
                for raw_item in req.merged_groups:
                    if not isinstance(raw_item, str) or not re.match(GROUP_ID, raw_item):
                        skipped_anchored_merge = True
                        continue
                    if raw_item.startswith("L"):
                        if not raw_item.startswith(ns_prefix):
                            skipped_anchored_merge = True
                            continue
                        raw_old = raw_item[len(ns_prefix):]
                        ns_old = raw_item
                    elif raw_item.startswith(("m_", "s_")):
                        if not raw_item.startswith(f"{track_prefix}_"):
                            skipped_anchored_merge = True
                            continue
                        raw_old = raw_item[2:]
                        ns_old = f"{ns_prefix}{raw_old}"
                    else:
                        raw_old = raw_item
                        ns_old = f"{ns_prefix}{raw_old}"
                    if not raw_old or ns_old == ns_group or ns_old in seen_old:
                        continue
                    seen_old.add(ns_old)
                    if ns_old in anchored_set:
                        skipped_anchored_merge = True
                        continue
                    old_members = [
                        sid for sid, info in mstate["segments"].items()
                        if info.get("group") == ns_old
                    ]
                    if any(mstate["segments"][sid].get("live_session_id") != req.live_session_id for sid in old_members):
                        skipped_anchored_merge = True
                        continue
                    if not old_members:
                        applied_merged_groups.append(f"{track_prefix}_{raw_old}")
                        continue
                    target_label_pid = ((mstate.get("group_labels") or {}).get(ns_group) or {}).get("profile_id")
                    if target_label_pid and rej_index and target_label_pid in self._rejected_profiles_for_members(
                        mstate, old_members, _ensure_segs_by_id(), rejection_index=rej_index,
                    ):
                        skipped_anchored_merge = True
                        continue
                    for sid in old_members:
                        mstate["segments"][sid]["group"] = ns_group
                        if sid in overlay_sids:
                            self.wb.store._put(
                                db, LIVE_SEG_KIND, f"{mid}:{sid}",
                                {"meeting_id": mid, "segment_id": sid, "info": mstate["segments"][sid]},
                            )
                    _pop_group_suggestion_everywhere(ns_old)
                    applied_merged_groups.append(f"{track_prefix}_{raw_old}")

            # Note: NEVER write confirmed_segments here (V1.2 L91 preview-only confirmation law)!
            new_seg_info = {
                "quality": req.quality,
                "group": ns_group,
                "voiced_ms": req.voiced_ms,
                "source": req.source,
                "epoch": req.capture_epoch,
                "basis": incoming_basis,
                "acoustic_revision": incoming_acoustic_rev,
                "live_session_id": req.live_session_id,
                "revision": req.revision,
                "audio_start_ms": wb_seg.get("audio_start_ms"),
                "audio_end_ms": wb_seg.get("audio_end_ms"),
                **({"enroll_eligible": req.enroll_eligible} if req.enroll_eligible is not None else {}),
            }
            self.wb.store._put(
                db, LIVE_SEG_KIND, f"{mid}:{req.segment_id}",
                {"meeting_id": mid, "segment_id": req.segment_id, "info": new_seg_info},
            )
            overlay_sids.add(req.segment_id)
            mstate["segments"][req.segment_id] = new_seg_info

            # Suggestion digest, bimodal withdrawal & span-rejection gating: mismatch strips suggestion only (G4 / G5).
            if ns_group:
                has_rejections = bool(mstate.get("rejection_records"))
                if not skipped_anchored_merge and (req.suggested_profile_id or req.clear_group_suggestion):
                    current_digest, active_samples = self._compute_match_snapshot_digest(
                        db, agent["project_id"], owner["id"], settings, mstate
                    )
                    eligible_pids = {s["profile_id"] for s in active_samples}
                    digest_matches = bool(
                        current_digest is not None
                        and req.used_match_snapshot_digest
                        and hmac.compare_digest(current_digest, req.used_match_snapshot_digest)
                    )
                    if req.suggested_profile_id:
                        if (
                            digest_matches
                            and req.suggested_profile_id in eligible_pids
                            and ns_group not in (mstate.get("group_labels") or {})
                        ):
                            rejected_hit = False
                            if has_rejections:
                                _ensure_overlays_loaded()
                                group_members = [
                                    sid for sid, info in mstate["segments"].items()
                                    if (mstate["segment_overrides"].get(sid, {}).get("manual_group") or info.get("group")) == ns_group
                                ]
                                rej_pids = self._rejected_profiles_for_members(
                                    mstate, group_members, _ensure_segs_by_id(),
                                )
                                rejected_hit = req.suggested_profile_id in rej_pids
                            if not rejected_hit:
                                mstate["group_suggestions"][ns_group] = {
                                    "profile_id": req.suggested_profile_id,
                                    "confidence_band": req.confidence_band or "medium",
                                    "match_snapshot_digest": current_digest,
                                }
                    elif req.clear_group_suggestion and digest_matches and ns_group not in (mstate.get("group_labels") or {}):
                        _pop_group_suggestion_everywhere(ns_group)

                # Always re-verify existing suggestion on ns_group against G5 rejections across combined members!
                existing_sugg = (mstate.get("group_suggestions") or {}).get(ns_group)
                if existing_sugg and has_rejections:
                    sugg_pid = existing_sugg.get("profile_id")
                    if not needs_full_reconcile and not applied_merged_groups:
                        rej_idx = self._build_rejection_index(mstate)
                        if sugg_pid and self._is_profile_rejected_for_segment(rej_idx, sugg_pid, req.segment_id, wb_seg):
                            _pop_group_suggestion_everywhere(ns_group)
                    else:
                        _ensure_overlays_loaded()
                        combined_members = [
                            sid for sid, info in mstate["segments"].items()
                            if (mstate["segment_overrides"].get(sid, {}).get("manual_group") or info.get("group")) == ns_group
                        ]
                        rej_pids = self._rejected_profiles_for_members(
                            mstate, combined_members, _ensure_segs_by_id(),
                        )
                        if sugg_pid in rej_pids:
                            _pop_group_suggestion_everywhere(ns_group)

            # Skip O(N) _prune_groups when adding/updating a monotonic non-overlap speech segment
            # without losing any existing group's non-overlap membership.
            needs_prune = bool(
                needs_full_reconcile
                or applied_merged_groups
                or req.quality == "overlap"
                or (prev_group is not None and prev_group != ns_group)
                or (prev_quality is not None and prev_quality != "overlap" and req.quality == "overlap")
            )
            if needs_prune:
                _ensure_overlays_loaded()
                self._prune_groups(mstate)

            anchored_after = self._anchored_live_groups(
                mstate, settings, live_gen, track_prefix,
                db=db, undo_entries=_get_undo_entries(), live_overlays_loaded=overlays_loaded,
            )
            anchored_raw = sorted(gid[len(ns_prefix):] for gid in anchored_after if gid.startswith(ns_prefix))
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self._save_meeting_state_in(db, mid, mstate, overlay_sids)
            return {
                "accepted": True,
                "group": ns_group,
                "applied_merged_groups": applied_merged_groups,
                "anchored_groups": anchored_raw,
            }


def register_speaker_local(app, wb, body):
    token = app.config.get("WORKBENCH_SPEAKER_LOCAL_TOKEN")
    if not (isinstance(token, str) and len(token) >= 16):
        return None
    service = wb.speaker_local = SpeakerLocalService(wb)
    app.extensions["speaker_local"] = service

    def owner():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", UNAVAILABLE, 404)
        return g.member

    def native():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "agent", UNAVAILABLE, 404)
        presented = request.headers.get("X-Vera-Speaker-Local-Token", "")
        require(hmac.compare_digest(presented.encode(), token.encode()), UNAVAILABLE, 404)
        return g.member

    def reply(data, status=200):
        return jsonify(data), status, {"Cache-Control": "no-store"}

    @app.get("/live/v2/speaker-local/settings")
    def speaker_local_get_settings():
        return reply(service.get_settings(owner()))

    @app.put("/live/v2/speaker-local/settings")
    def speaker_local_put_settings():
        return reply(service.update_settings(owner(), body(SpeakerLocalSettingsUpdate)))

    @app.get("/live/v2/speaker-local/profiles")
    def speaker_local_list_profiles():
        return reply(service.list_profiles(owner()))

    @app.post("/live/v2/speaker-local/profiles/enroll")
    def speaker_local_enroll_profile():
        return reply(service.enroll_profile(owner(), body(ProfileEnrollRequest)), 201)

    @app.patch("/live/v2/speaker-local/profiles/<pid>")
    def speaker_local_update_profile(pid):
        require(len(pid) == 32 and all(c in "0123456789abcdef" for c in pid), UNAVAILABLE, 404)
        return reply(service.update_profile(owner(), pid, body(ProfileUpdateRequest)))

    @app.delete("/live/v2/speaker-local/profiles/<pid>/samples/<sid>")
    def speaker_local_remove_sample(pid, sid):
        require(
            len(pid) == 32 and len(sid) == 32
            and all(c in "0123456789abcdef" for c in pid + sid),
            UNAVAILABLE,
            404,
        )
        return reply(service.remove_sample(owner(), pid, sid))

    etag_lock = threading.Lock()
    etag_cache = {}

    def clear_speaker_etags(external=False):
        if external:
            with etag_lock:
                etag_cache.clear()

    wb.store.add_invalidation_listener(clear_speaker_etags)

    @app.get("/live/v2/meetings/<mid>/speaker-local")
    def speaker_local_meeting_view(mid):
        actor = owner()
        wb.store.sync_external_version()
        version = wb._home_version
        health = service.vault_health_signature(actor["project_id"], actor["id"])
        key = (version, actor["project_id"], actor["id"], mid, health)
        now = service.now()
        validator = request.headers.get("If-None-Match")
        if validator:
            with etag_lock:
                cached = etag_cache.get(key)
            if cached and cached[1] <= now < cached[2]:
                matched = match_if_none_match(validator, cached[0])
                if matched is not None:
                    return "", 304, {"ETag": matched, "Cache-Control": "no-store"}

        # Sample and job expiry can change the projection without a DB write.
        # Capture their deadlines in the very same snapshot as the response.
        meta = {}
        data = service.meeting_view(actor, mid, meta_out=meta)
        response = jsonify(data)
        response.headers["Cache-Control"] = "no-store"
        wb.store.sync_external_version()
        if (version == wb._home_version
                and health == service.vault_health_signature(actor["project_id"], actor["id"])):
            ttl = 10.0 if data["analysis"]["state"] in {"queued", "running"} else 60.0
            digest = hashlib.sha256(response.get_data()).hexdigest()[:24]
            etag = (
                f'"sl:{wb.boot_id}:{version}:{actor["id"]}:{mid}:'
                f'{meta["meeting_version"]}:{meta["min_next_expiry_ts"]}:{health}:{digest}"'
            )
            response.headers["ETag"] = etag
            with etag_lock:
                if len(etag_cache) >= 64:
                    etag_cache.clear()
                etag_cache[key] = (etag, meta["valid_from"], min(meta["now"] + ttl, meta["min_next_expiry_ts"]))
        return response

    @app.post("/live/v2/meetings/<mid>/speaker-local/consent")
    def speaker_local_meeting_consent(mid):
        return reply(service.set_meeting_consent(owner(), mid, body(MeetingSpeakerConsent)))

    @app.post("/live/v2/meetings/<mid>/speaker-local/analyze")
    def speaker_local_meeting_analyze(mid):
        return reply(service.trigger_analysis(owner(), mid, body(MeetingAnalyzeRequest)))

    @app.post("/live/v2/meetings/<mid>/speaker-local/label")
    def speaker_local_meeting_label(mid):
        return reply(service.apply_label(owner(), mid, body(MeetingLabelAction)))

    @app.post("/live/v2/meetings/<mid>/speaker-local/named-export")
    def speaker_local_meeting_named_export(mid):
        return reply(service.named_export(owner(), mid))

    @app.get("/internal/live/v2/speaker-local/pending")
    def speaker_local_internal_pending():
        hb_job = request.args.get("heartbeat_job_id")
        hb_tok = request.args.get("claim_token")
        jobs = service.pending_jobs(native(), heartbeat_job_id=hb_job, heartbeat_claim_token=hb_tok)
        if request.args.get("bounded_voice") != "1":
            jobs["enrollments"] = [job for job in jobs["enrollments"] if not job.get("bounded")]
        return reply(jobs)

    @app.post("/internal/live/v2/speaker-local/vault-health")
    def speaker_local_internal_vault_health():
        return reply(service.record_vault_health(native(), body(NativeVaultHealthReport)))

    @app.get("/internal/live/v2/speaker-local/samples/<sid>/status")
    def speaker_local_internal_sample_status(sid):
        version = request.args.get("sample_version", type=int)
        require(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid) and version is not None, UNAVAILABLE, 404)
        return reply(service.sample_activation_status(native(), sid, version))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-local/live-boundary")
    def speaker_local_internal_live_boundary(mid):
        return reply(service.live_boundary(native(), mid, body(NativeLiveBoundary)))

    @app.post("/internal/live/v2/speaker-local/samples/<sid>/receipt")
    def speaker_local_internal_sample_receipt(sid):
        require(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid), UNAVAILABLE, 404)
        return reply(service.sample_receipt(native(), sid, body(NativeSampleReceipt)))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/claim")
    def speaker_local_internal_analyze_claim(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        result = service.claim_analysis(native(), job_id)
        return reply(result, 409 if result.get("code") == "speaker_scope_changed" else 200)

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/heartbeat")
    def speaker_local_internal_analyze_heartbeat(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.heartbeat_analysis(native(), job_id, body(NativeAnalyzeHeartbeat)))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/complete")
    def speaker_local_internal_analyze_complete(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        result = service.complete_analysis(native(), job_id, body(NativeAnalyzeComplete))
        return reply(result, 409 if result.get("code") == "speaker_scope_changed" else 200)

    @app.get("/internal/live/v2/meetings/<mid>/speaker-local/live-config")
    def speaker_local_internal_live_config(mid):
        alloc = request.args.get("allocate_session") in {"1", "true", "yes"}
        epoch = request.args.get("capture_epoch")
        return reply(service.live_config(native(), mid, allocate_session=alloc, capture_epoch=epoch))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-local/live-segment")
    def speaker_local_internal_live_segment(mid):
        return reply(service.ingest_live_segment(native(), mid, body(NativeLiveSegment)))

    return service
