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
import json
import re
import secrets
import time
import unicodedata
from copy import deepcopy
from pathlib import Path
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.recording_archive import audio_file_identity, merged_audio_fallback_track, same_persisted_identity
from live.speaker_attribution import LOCAL_CLIENTS, _get
from live.store import LiveError, require

SETTINGS_KIND = "wb_voice_local_settings"
MEETING_KIND = "wb_voice_local_meeting"
PROFILE_KIND = "wb_voice_local_profile"
SAMPLE_KIND = "wb_voice_local_sample"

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
           WHERE kind IN ('member','wb_voice_local_meeting','wb_voice_local_profile','wb_voice_local_sample')
             AND kind='wb_voice_local_meeting'
             AND json_extract(data, '$.project_id')=?
             AND (
                 json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                 OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
             )""",
        (project_id,),
    )
    return [(k, json.loads(raw)) for k, raw in rows]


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


def _can_undo(settings: dict, mstate: dict) -> bool:
    history = mstate.get("history")
    if not (settings["enabled"] and mstate["enabled"] and history):
        return False
    return all(history[-1].get(key) == value for key, value in _history_generations(settings, mstate).items())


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
HISTORY_FIELDS = (
    "group_labels", "confirmed_segments", "segment_overrides", "group_suggestions", "rejection_records",
    "legacy_review_groups", "legacy_review_segments",
)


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
    outcome: Literal["active", "failed", "removed", "unallocated"]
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
        self._verified_imports: dict[tuple[str, str], list[int]] = {}
        self._vault_health: dict[tuple[str, str], dict] = {}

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
                    if dirty:
                        mstate["version"] = int(mstate.get("version", 0)) + 1
                        self.wb.store._put(db, MEETING_KIND, mid, mstate)
                for sid, s in _all_by_project(db, SAMPLE_KIND, project_id):
                    if s.get("owner_id") == owner["id"] and s.get("state") == "waiting_vault":
                        self._freeze_sample(db, sid, s)
            elif not change.live_suggestions_enabled:
                for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                    mstate = self._ensure_schema_v3(db, mstate, persist=False)
                    if mstate.get("group_suggestions"):
                        mstate["group_suggestions"] = {}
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
        rows = db.execute("SELECT id, data FROM records WHERE kind=?", (MEETING_KIND,)).fetchall()
        for mid, raw in rows:
            mstate = json.loads(raw)
            mstate = self._ensure_schema_v3(db, mstate, persist=True)
            dirty = False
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

    def _meeting(self, db, project_id: str, mid: str) -> dict:
        meeting = _get(db, "wb_meeting", mid)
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
        return meeting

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
                override.pop("manual_group")
                if not (override.get("cleared") or override.get("display_name")):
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
    def _reconcile_segment_basis(cls, mstate: dict, segments: dict[str, dict]) -> None:
        """Run on a transaction-local copy, before projecting labels or inferring new groups."""
        raw = mstate["segments"]
        confirmed = mstate["confirmed_segments"]
        overrides = mstate["segment_overrides"]
        reviews = mstate["legacy_review_segments"]
        changed_groups = set()
        for sid in set(raw) | set(confirmed) | set(overrides):
            current = _segment_basis(segments.get(sid))
            info = raw.get(sid) or {}
            override = overrides.get(sid) or {}
            label = confirmed.get(sid) or {}
            revision = (segments.get(sid) or {}).get("acoustic_revision", 0)
            if info and (not current or (info.get("basis") or _segment_basis(info)) != current
                         or info.get("acoustic_revision", 0) != revision):
                raw.pop(sid)
                changed_groups.add(info.get("group"))
            stale_override = override and (not current or override.get("basis") != current
                                            or override.get("acoustic_revision", 0) != revision)
            stale_label = label and (not current or label.get("basis") != current
                                     or label.get("acoustic_revision", 0) != revision)
            if stale_override:
                changed_groups.add(override.get("manual_group"))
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
                changed_groups.add(info.get("group"))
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
            self.wb.store._put(db, MEETING_KIND, mid, migrated)
        return migrated

    def _meeting_state_in(self, db, meeting: dict, owner_id: str, settings: dict, *, persist_migration: bool = True) -> dict:
        row = _get(db, MEETING_KIND, meeting["id"])
        if row and row.get("project_id") == meeting["project_id"]:
            require(row.get("owner_id") == owner_id, UNAVAILABLE, 404)
            return self._ensure_schema_v3(db, row, persist=persist_migration)
        return self._empty_meeting_state(meeting, owner_id, settings)

    def _is_job_expired(self, job: dict, now: float) -> tuple[bool, str | None]:
        st = job.get("state")
        if st == "queued":
            q_exp = job.get("queued_expires_at")
            if isinstance(q_exp, (int, float)) and now >= q_exp:
                return True, "本机分人引擎未就绪或未响应，请检查模型状态后重试。"
        elif st == "running":
            l_exp = job.get("lease_expires_at")
            if isinstance(l_exp, (int, float)) and now >= l_exp:
                return True, "本机发言人分析响应超时，请点击重新分析。"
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
        changed = False
        for sid, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("state") in {"waiting_vault", "active"} and sample.get("expires_at", 0) <= now:
                self._freeze_sample(db, sid, sample)
                changed = True
        if changed:
            self._bump_match_auth_generation(db)
        return changed

    def _freeze_sample(self, db, sid: str, sample: dict):
        if sample.get("state") in {"cleanup_pending", "removed"}:
            return
        updated = dict(sample)
        updated["version"] = int(sample.get("version", 1)) + 1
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

    def has_pending_work(self, db, project_id: str) -> bool:
        now = self.now()
        for _, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("state") == "cleanup_pending":
                return True
        for _, mstate in _all_by_project(db, MEETING_KIND, project_id):
            job = mstate.get("analysis_job") or {}
            if job.get("state") in {"queued", "running"}:
                expired, _ = self._is_job_expired(job, now)
                if not expired:
                    return True
        return False

    def delete_meeting(self, db, mid: str, project_id: str):
        """Run inside meeting deletion fence transaction."""
        db.execute(
            "DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.project_id')=?",
            (MEETING_KIND, mid, project_id),
        )
        froze_any = False
        for sid, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("meeting_id") == mid:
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
    def _has_cross_source_overlap(seg: dict, all_segs: list[dict]) -> bool:
        s1 = seg.get("audio_start_ms")
        e1 = seg.get("audio_end_ms")
        epoch = seg.get("capture_epoch")
        source = seg.get("source")
        sid = seg.get("segment_id")
        if not isinstance(s1, int) or not isinstance(e1, int) or not epoch or not source:
            return False
        for other in all_segs:
            if other.get("segment_id") == sid:
                continue
            if other.get("capture_epoch") != epoch or other.get("source") == source:
                continue
            s2 = other.get("audio_start_ms")
            e2 = other.get("audio_end_ms")
            if isinstance(s2, int) and isinstance(e2, int) and s2 < e1 and s1 < e2:
                return True
        return False

    @classmethod
    def _can_enroll_on_track(
        cls,
        chosen: dict | None,
        info: dict | None,
        seg: dict,
        all_segs: list[dict],
    ) -> bool:
        if not chosen:
            return False
        if info and (info.get("quality") == "overlap" or info.get("enroll_eligible") is False):
            return False
        if chosen.get("source") == "merged":
            # Merged audio mixes microphone + system. Unless LS-EEND already confirmed non-overlap
            # directly on source=="merged", refuse enrolling windows that overlap another track's segment.
            if not (info and info.get("source") == "merged" and info.get("quality") != "overlap"):
                if cls._has_cross_source_overlap(seg, all_segs):
                    return False
        return True

    def _pending_enrollment_valid(self, db, sample: dict, settings: dict, owner: dict | None) -> bool:
        """Enrollment approves one window, independently of later name edits or group changes."""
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
        if info and (info.get("basis") != basis or info.get("acoustic_revision", 0) != segment.get("acoustic_revision", 0)):
            info = None
        all_segments = self._meeting_segments(db, meeting) if chosen["source"] == "merged" else []
        return self._can_enroll_on_track(chosen, info, segment, all_segments)

    def _active_samples_wire(self, db, project_id: str, owner_id: str) -> list[dict]:
        now = self.now()
        active_profiles = {
            pid for pid, prof in _all_by_project(db, PROFILE_KIND, project_id)
            if prof.get("owner_id") == owner_id and prof.get("state") == "active"
        }
        items = []
        for sid, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if (
                sample.get("owner_id") == owner_id
                and sample.get("profile_id") in active_profiles
                and sample.get("state") == "active"
                and sample.get("model_generation") == DEFAULT_MODEL_GENERATION
                and sample.get("expires_at", 0) > now
            ):
                items.append({
                    "profile_id": sample["profile_id"],
                    "sample_id": sid,
                    "physical_version": int(sample.get("physical_version", 1)),
                    "model_generation": sample["model_generation"],
                })
        items.sort(key=lambda item: (item["profile_id"], item["sample_id"]))
        return items

    def _compute_match_snapshot_digest(
        self,
        db,
        project_id: str,
        owner_id: str,
        settings: dict,
        mstate: dict | None = None,
    ) -> tuple[str | None, list[dict]]:
        if not settings.get("enabled") or not settings.get("live_suggestions_enabled", True):
            return None, []
        if mstate is not None and (not mstate.get("enabled") or not mstate.get("match_enabled", True)):
            return None, []
        samples = self._active_samples_wire(db, project_id, owner_id)
        if not samples:
            return None, []
        by_profile: dict[str, list[list]] = {}
        for item in samples:
            by_profile.setdefault(item["profile_id"], []).append([
                item["sample_id"],
                item["physical_version"],
                item["model_generation"],
            ])
        payload = {
            "model_generation": DEFAULT_MODEL_GENERATION,
            "match_auth_generation": int(settings.get("match_auth_generation", 1)),
            "meeting_match_gen": int(mstate.get("match_gen", 1)) if mstate is not None else 0,
            "profiles": sorted([[pid, rows] for pid, rows in by_profile.items()]),
        }
        return _sha256_json(payload)[:32], samples

    def _compute_vault_cohort_digest(
        self,
        db,
        project_id: str,
        owner_id: str,
        settings: dict,
    ) -> tuple[str | None, list[dict]]:
        if not settings.get("enabled"):
            return None, []
        samples = self._active_samples_wire(db, project_id, owner_id)
        if not samples:
            return None, []
        by_profile: dict[str, list[list]] = {}
        for item in samples:
            by_profile.setdefault(item["profile_id"], []).append([
                item["sample_id"],
                item["physical_version"],
                item["model_generation"],
            ])
        payload = {
            "model_generation": DEFAULT_MODEL_GENERATION,
            "match_auth_generation": int(settings.get("match_auth_generation", 1)),
            "profiles": sorted([[pid, rows] for pid, rows in by_profile.items()]),
        }
        return _sha256_json(payload)[:32], samples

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
    ) -> set[str]:
        ns_prefix = f"L{live_gen}_{track_prefix}_"
        anchored: set[str] = set()
        named_pids: set[str] = set()
        raw_segs = mstate.get("segments") or {}
        cur_overrides = mstate.get("segment_overrides") or {}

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
                ug = (raw_segs.get(sid) or {}).get("group")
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
            for snap in mstate.get("history") or ():
                # Strictly exclude unconfirmed snapshot["group_suggestions"]; only anchor rejection_records
                # when they target an active named profile in this meeting (G5).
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
                rej_spans: list[dict] = []
                for rec in relevant_recs:
                    rej_sids.update(s for s in (rec.get("segment_ids") or ()) if isinstance(s, str))
                    rej_spans.extend(sp for sp in (rec.get("spans") or ()) if isinstance(sp, dict))
                for sid, info in raw_segs.items():
                    if not isinstance(info, dict):
                        continue
                    matched = sid in rej_sids
                    if not matched and rej_spans:
                        basis = info.get("basis")
                        if isinstance(basis, list) and len(basis) == 4:
                            seg_span = {"epoch": basis[0], "source": basis[1], "start_ms": basis[2], "end_ms": basis[3]}
                        elif isinstance(info.get("audio_start_ms"), int) and isinstance(info.get("audio_end_ms"), int):
                            seg_span = {
                                "epoch": info.get("capture_epoch") or info.get("epoch") or "",
                                "source": info.get("original_source") or info.get("source") or "",
                                "start_ms": info["audio_start_ms"],
                                "end_ms": info["audio_end_ms"],
                            }
                        else:
                            seg_span = None
                        if seg_span is not None and any(cls._spans_overlap(seg_span, rs) for rs in rej_spans):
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
    def _anchored_raw_by_source(cls, mstate: dict, settings: dict, live_gen: int) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for source, track_prefix in (("microphone", "m"), ("system", "s")):
            ns_prefix = f"L{live_gen}_{track_prefix}_"
            anchored = cls._anchored_live_groups(mstate, settings, live_gen, track_prefix)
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
                epoch_durations[ep] = max(epoch_durations[ep], int(rec.get("duration_ms") or 0))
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

    def _rejected_profiles_for_members(
        self,
        mstate: dict,
        member_sids: list[str],
        segs_by_id: dict[str, dict],
    ) -> set[str]:
        records = mstate.get("rejection_records") or []
        if not records or not member_sids:
            return set()
        member_set = set(member_sids)
        member_spans = []
        for sid in member_sids:
            seg = segs_by_id.get(sid)
            if seg and isinstance(seg.get("audio_start_ms"), int) and isinstance(seg.get("audio_end_ms"), int):
                member_spans.append({
                    "epoch": seg.get("capture_epoch") or "",
                    "source": seg.get("source") or "",
                    "start_ms": seg["audio_start_ms"],
                    "end_ms": seg["audio_end_ms"],
                })
        rejected: set[str] = set()
        for rec in records:
            pid = rec.get("profile_id")
            if not pid or pid in rejected:
                continue
            if member_set.intersection(rec.get("segment_ids") or ()):
                rejected.add(pid)
                continue
            rec_spans = rec.get("spans") or ()
            if any(self._spans_overlap(ms, rs) for ms in member_spans for rs in rec_spans):
                rejected.add(pid)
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
            v_digest, v_samples = self._compute_vault_cohort_digest(db, owner["project_id"], owner["id"], settings)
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
    def _analysis_scope(meeting, mstate, settings, segments):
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
        windows = {s["segment_id"]: _audio_stamp(s) for s in segments if _segment_basis(s)}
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
    ) -> dict:
        if mstate is None:
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=persist_migration)
        if all_segs is None:
            all_segs = self._meeting_segments(db, meeting)
        if selected_tracks is None:
            selected_tracks = {}
        segs_by_id = {s["segment_id"]: s for s in all_segs if _segment_basis(s)}
        self._reconcile_segment_basis(mstate, segs_by_id)
        enabled = settings["enabled"] and mstate["enabled"]
        now = self.now()
        profiles_by_id = {
            pid: p for pid, p in _all_by_project(db, PROFILE_KIND, owner["project_id"])
            if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
        }
        current_digest, active_samples = self._compute_match_snapshot_digest(
            db, owner["project_id"], owner["id"], settings, mstate
        )
        eligible_profile_ids = {s["profile_id"] for s in active_samples}

        tracks = self._saved_tracks(meeting)
        output_root = Path(self.wb.writer_for(meeting).root)
        can_analyze = enabled and bool(tracks) and 0 < len(segs_by_id) <= MAX_ANALYZE_SEGMENTS

        # Project expired job state cleanly even in read transactions.
        job_view = dict(mstate.get("analysis_job") or {"state": "idle"})
        expired, exp_msg = self._is_job_expired(job_view, now)
        if expired:
            job_view = {
                "job_id": job_view.get("job_id"),
                "state": "failed",
                "updated_at": now,
                "attempt": int(job_view.get("attempt", 1)),
                "error": exp_msg,
            }
        # Strip internal fields (claim_token, expected_segments) from owner-facing view.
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

        # Build group membership list and number groups descending by segment count
        # (tie-break by first appearance) so the primary speaker is always "声音 1".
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

        def _resolve_name(entry: dict | None) -> tuple[str | None, str | None, int]:
            if not entry or not entry.get("display_name"):
                return None, None, 0
            pid = entry.get("profile_id") or ""
            prof = profiles_by_id.get(pid)
            if prof:
                return prof["display_name"], pid, int(prof.get("version", 1))
            return entry["display_name"], None, 0

        # Resolve per-group valid suggestion & span-inherited rejections.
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
                rej_pids = self._rejected_profiles_for_members(mstate, group_members[gid], segs_by_id)
                if pid not in rej_pids:
                    prof = profiles_by_id[pid]
                    valid_sugg_by_group[gid] = {
                        "profile_id": pid,
                        "profile_version": int(prof.get("version", 1)),
                        "suggested_name": prof["display_name"],
                        "confidence_band": sugg.get("confidence_band", "medium"),
                    }

        seg_view: dict[str, dict] = {}
        group_confirmed_counts: dict[str, int] = {gid: 0 for gid in group_order}
        group_tentative_counts: dict[str, int] = {gid: 0 for gid in group_order}
        group_legacy_counts: dict[str, int] = {gid: 0 for gid in group_order}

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
            if enabled and tracks:
                track_key = (seg["capture_epoch"], seg["source"])
                if track_key not in selected_tracks:
                    selected_tracks[track_key] = self._resolve_track_for_segment(meeting, seg, tracks, output_root)
                if selected_tracks[track_key] is None:
                    can_analyze = False
                elif end_ms - start_ms >= 2500:
                    chosen_track = selected_tracks[track_key]
            can_enroll = self._can_enroll_on_track(chosen_track, info, seg, all_segs)

            quality = (info or {}).get("quality", "unresolved")
            gid = override.get("manual_group") or (info or {}).get("group")
            voiced_ms = int((info or {}).get("voiced_ms", 0))

            # Precedence:
            # 1. Explicit single-segment override (cleared or manual display_name)
            # 2. Preview-confirmed per-utterance identity (confirmed_segments[sid])
            # 3. Overlap
            # 4. Legacy single-segment review (build 82 migration)
            # 5. Group-level tentative_group / legacy_review / suggestion / anonymous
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
                name, pid, _ = _resolve_name(override)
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
                    group_confirmed_counts[gid] += 1
            elif conf and conf.get("display_name"):
                name, pid, _ = _resolve_name(conf)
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
                    group_confirmed_counts[gid] += 1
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
                name, pid, _ = _resolve_name(leg_seg)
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
                    group_legacy_counts[gid] += 1
            elif gid:
                glbl = group_labels.get(gid)
                lgrp = legacy_groups.get(gid)
                vsugg = valid_sugg_by_group.get(gid)
                if glbl and glbl.get("display_name"):
                    # Strict V1.2 L91 & G5: utterance was NOT in confirmed_segments -> tentative_group, never confirmed;
                    # never auto-project a profile identity onto a span the user explicitly rejected for that profile.
                    name, pid, _ = _resolve_name(glbl)
                    if pid and pid in self._rejected_profiles_for_members(mstate, [sid], segs_by_id):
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
                        group_tentative_counts[gid] += 1
                elif lgrp and lgrp.get("display_name"):
                    name, pid, _ = _resolve_name(lgrp)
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
                    group_legacy_counts[gid] += 1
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

            entry["segment_state_token"] = _sha256_json({
                "mid": meeting["id"],
                "sid": sid,
                **_audio_stamp(seg),
                "track": [chosen_track["source"], chosen_track["identity"]] if chosen_track else None,
                "authorization": _consent_generations(settings, mstate),
                "effective": {key: value for key, value in entry.items() if key != "group_number"},
                "cleared": bool(override.get("cleared")),
                "manual_group": override.get("manual_group"),
                "legacy_identity": [leg_seg.get("display_name"), leg_seg.get("profile_id")] if leg_seg else None,
            })[:24]
            seg_view[sid] = entry

        # Compute per-group summaries & full-state group_state_token (G5 / R05).
        groups_out = []
        for gid in group_order:
            idx = group_index[gid]
            members = group_members[gid]
            glbl = group_labels.get(gid)
            lgrp = legacy_groups.get(gid)
            vsugg = valid_sugg_by_group.get(gid)
            c_cnt = group_confirmed_counts[gid]
            t_cnt = group_tentative_counts[gid]
            l_cnt = group_legacy_counts[gid]

            # Build deterministic member snapshot covering bounds + effective state/name (catches member-unchanged concurrent edits!).
            member_fingerprints = [[sid, seg_view[sid]["segment_state_token"]] for sid in sorted(members)]

            label_name, label_pid, label_pver = _resolve_name(glbl)
            leg_name, leg_pid, leg_pver = _resolve_name(lgrp)

            group_state_token = _sha256_json({
                "mid": meeting["id"],
                "gid": gid,
                "authorization": _consent_generations(settings, mstate),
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
                groups_out.append({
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
                })
            elif lgrp and leg_name:
                groups_out.append({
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
                })
            elif vsugg:
                groups_out.append({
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
                })
            else:
                groups_out.append({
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
                })

            # Expose group_state_token on each segment of this group for 1-click UI actions.
            for sid in members:
                if sid in seg_view:
                    seg_view[sid]["group_state_token"] = group_state_token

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
                "mid": meeting["id"],
                "authorization": _consent_generations(settings, mstate),
                "tentative_groups": tentative_token_pairs,
            })[:24]
            if tentative_token_pairs
            else None
        )

        v_digest, v_samples = self._compute_vault_cohort_digest(
            db, owner["project_id"], owner["id"], settings
        )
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

        history_required, consent_token = self._analysis_scope(meeting, mstate, settings, all_segs)
        return {
            "schema_version": SCHEMA_VERSION,
            "feature_enabled": settings["enabled"],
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

    def meeting_view(self, actor: dict, mid: str) -> dict:
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            state = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=False)
            if settings["enabled"] and state["enabled"] and meeting.get("input_kind") == "audio_file":
                self._verify_import(meeting, self.wb.writer_for(meeting).root)
            return self._project_meeting_view(db, owner, meeting, settings, mstate=state)

    def set_meeting_consent(self, actor: dict, mid: str, req: MeetingSpeakerConsent) -> dict:
        if req.enabled:
            self._prepare_import(actor, mid, enabling=True)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            if req.enabled:
                require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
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
                for sid, sample in _all_by_project(db, SAMPLE_KIND, owner["project_id"]):
                    if (sample.get("owner_id") == owner["id"] and sample.get("meeting_id") == mid
                            and sample.get("state") == "waiting_vault"):
                        self._freeze_sample(db, sid, sample)
            elif not mstate["match_enabled"]:
                mstate["group_suggestions"] = {}
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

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
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            _require_enabled(settings, mstate)
            _, expected, _ = self._build_analysis_manifest(db, meeting)
            history, consent = self._analysis_scope(meeting, mstate, settings, self._meeting_segments(db, meeting))
            if history or req.include_history:
                require(req.include_history, "请先确认允许处理整场历史录音，包括曾关闭识别的时段", 409,
                        code="speaker_history_consent_required")
                _require_token(consent, req.expected_consent_token)
                mstate["history_grant_gen"] = int(mstate.get("history_grant_gen", 0)) + 1
                _, consent = self._analysis_scope(meeting, mstate, settings, self._meeting_segments(db, meeting))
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
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

    def apply_label(self, actor: dict, mid: str, req: MeetingLabelAction) -> dict:
        self._prepare_import(actor, mid)
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            _require_enabled(settings, mstate)
            if self._sweep_expired_samples(db, owner["project_id"]):
                settings = self._settings_in(db)
            all_segs = self._meeting_segments(db, meeting)
            segs_by_id = {s["segment_id"]: s for s in all_segs}

            if req.action == "undo":
                require(_can_undo(settings, mstate), "没有可撤销的本轮发言人标注操作", 409)
                previous = mstate["history"].pop()
                for key in HISTORY_FIELDS:
                    mstate[key] = previous[key]
                current_digest, _ = self._compute_match_snapshot_digest(
                    db, owner["project_id"], owner["id"], settings, mstate
                )
                mstate["group_suggestions"] = {
                    gid: suggestion for gid, suggestion in mstate["group_suggestions"].items()
                    if current_digest and suggestion.get("match_snapshot_digest") == current_digest
                }
                self._reconcile_segment_basis(mstate, segs_by_id)
                anchors = self._anchored_groups(mstate)
                mstate["group_labels"] = {
                    gid: label for gid, label in mstate["group_labels"].items() if gid in anchors
                }
            else:
                # The same projection supplies the concurrency token and the exact eligible members.
                view = self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)
                self._apply_previewed_label(db, owner, settings, mstate, req, view, segs_by_id)

            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings, mstate=mstate, all_segs=all_segs)

    def _apply_previewed_label(
        self, db, owner: dict, settings: dict, mstate: dict, req: MeetingLabelAction, view: dict, segments: dict,
    ) -> None:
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

        snapshot = {key: deepcopy(mstate[key]) for key in HISTORY_FIELDS}
        snapshot.update(_history_generations(settings, mstate))
        mstate["history"] = [*mstate["history"], snapshot][-MAX_UNDO_HISTORY:]
        members = [key for key, entry in rows.items() if entry.get("group") == gid] if gid else []
        confirmed = mstate["confirmed_segments"]
        overrides = mstate["segment_overrides"]
        reviews = mstate["legacy_review_segments"]

        def manual_basis(key: str) -> dict:
            return {**_audio_stamp(segments[key]), "provenance": "manual"}

        def confirm(key: str, name: str, profile_id: str | None) -> None:
            confirmed[key] = {"display_name": name, "profile_id": profile_id, **manual_basis(key)}
            reviews.pop(key, None)

        if action == "name_segment":
            confirm(sid, req.display_name, req.profile_id)
            override = overrides.setdefault(sid, {})
            override.pop("cleared", None)
            override.update(confirmed[sid])
            if req.profile_id is None:
                override.pop("profile_id", None)

        elif action in {"clear_segment", "clear_legacy_segment"}:
            override = overrides.setdefault(sid, {})
            override.pop("display_name", None)
            override.pop("profile_id", None)
            override.update(cleared=True, **manual_basis(sid))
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
                    override.pop("cleared")
                    if not override.get("manual_group"):
                        overrides.pop(key)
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
                    override.pop("display_name")
                    override.pop("profile_id", None)
                    if not override.get("manual_group"):
                        overrides.pop(key)

        elif action == "merge_groups":
            for key in members:
                override = overrides.setdefault(key, {})
                override.update(manual_group=req.target_group_id, **manual_basis(key))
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

    def named_export(self, actor: dict, mid: str) -> dict:
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            view = self._project_meeting_view(db, owner, meeting, settings, persist_migration=False)
            segs = self._meeting_segments(db, meeting)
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
        with self.wb.store.read_transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            project_id = agent["project_id"]
            now = self.now()
            settings = self._settings_in(db)
            samples = _all_by_project(db, SAMPLE_KIND, project_id)
            active_meetings = _active_meetings_by_project(db, project_id)

            needs_write = False
            enrollments = []
            for sid, s in samples:
                state = s.get("state")
                if state in {"waiting_vault", "active"} and s.get("expires_at", 0) <= now:
                    needs_write = True
                    break
                if s.get("owner_id") != owner["id"]:
                    continue
                if state == "cleanup_pending":
                    needs_write = True
                    break
                if state == "waiting_vault":
                    if not self._pending_enrollment_valid(db, s, settings, owner):
                        needs_write = True
                        break
                    enrollments.append({
                        "sample_id": sid,
                        "profile_id": s["profile_id"],
                        "sample_version": int(s.get("version", 1)),
                        "output_root": s["output_root"],
                        "audio_path": s["audio_path"],
                        "audio_identity": s["audio_identity"],
                        "start_ms": int(s.get("start_ms", 0)),
                        "end_ms": int(s.get("end_ms", 0)),
                    })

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
                        mdigest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, mstate)
                        live_gen_val = int(valid_sess.get("live_gen") or mstate.get("live_gen") or 1)
                        active_live_sessions[mid] = {
                            "session_id": mstate["active_live_session"].get("session_id"),
                            "match_enabled": bool(settings["live_suggestions_enabled"] and mstate.get("match_enabled", True)),
                            "match_snapshot_digest": mdigest,
                            "anchored_groups": self._anchored_raw_by_source(mstate, settings, live_gen_val),
                        }

            if not needs_write:
                if samples:
                    global_digest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, None)
                    v_digest, v_samples = self._compute_vault_cohort_digest(db, project_id, owner["id"], settings)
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
                    payload_out["active_samples"] = v_samples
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
            for sid, s in _all_by_project(db, SAMPLE_KIND, project_id):
                if s.get("owner_id") != owner["id"]:
                    continue
                if s.get("state") == "waiting_vault" and not self._pending_enrollment_valid(db, s, settings, owner):
                    self._freeze_sample(db, sid, s)
                    s = _get(db, SAMPLE_KIND, sid)
                if s.get("state") == "cleanup_pending":
                    raw_removals.append((float(s.get("last_attempt_at") or 0.0), sid, s))
                elif s.get("state") == "waiting_vault":
                    enrollments.append({
                        "sample_id": sid,
                        "profile_id": s["profile_id"],
                        "sample_version": int(s.get("version", 1)),
                        "output_root": s["output_root"],
                        "audio_path": s["audio_path"],
                        "audio_identity": s["audio_identity"],
                        "start_ms": int(s.get("start_ms", 0)),
                        "end_ms": int(s.get("end_ms", 0)),
                    })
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
                        mdigest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, mstate)
                        live_gen_val = int(valid_sess.get("live_gen") or mstate.get("live_gen") or 1)
                        active_live_sessions[mid] = {
                            "session_id": mstate["active_live_session"].get("session_id"),
                            "match_enabled": bool(settings["live_suggestions_enabled"] and mstate.get("match_enabled", True)),
                            "match_snapshot_digest": mdigest,
                            "anchored_groups": self._anchored_raw_by_source(mstate, settings, live_gen_val),
                        }

            global_digest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, None)
            v_digest, v_samples = self._compute_vault_cohort_digest(db, project_id, owner["id"], settings)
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
                payload_out["active_samples"] = v_samples
            return payload_out

    def heartbeat_analysis(self, actor: dict, job_id: str, req: NativeAnalyzeHeartbeat) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            settings = self._settings_in(db)
            require(settings["enabled"], "本机发言人识别已关闭", 409)
            now = self.now()
            self._sweep_stale_analysis_jobs_in(db, agent["project_id"])
            for mid, mstate in _active_meetings_by_project(db, agent["project_id"]):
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
                if self._pending_enrollment_valid(db, sample, settings, owner):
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
            for mid, mstate in _all_by_project(db, MEETING_KIND, agent["project_id"]):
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
            match_digest, active_samples = self._compute_match_snapshot_digest(
                db, agent["project_id"], owner["id"], settings, target_state
            )
            v_digest, _ = self._compute_vault_cohort_digest(
                db, agent["project_id"], owner["id"], settings
            )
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
            rejected_by_segment: dict[str, list[str]] = {}
            for sid in expected_segments:
                rej = sorted(self._rejected_profiles_for_members(target_state, [sid], segs_by_id))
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
                "active_samples": active_samples if effective_match_enabled else [],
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
            for mid, mstate in _all_by_project(db, MEETING_KIND, agent["project_id"]):
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id:
                    target_mid = mid
                    target_state = self._ensure_schema_v3(db, mstate, persist=False)
                    break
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
            target_state["history"] = []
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
            current_digest, active_samples = self._compute_match_snapshot_digest(
                db, agent["project_id"], owner["id"], settings, target_state
            )
            eligible_pids = {s["profile_id"] for s in active_samples}
            digest_matches = bool(
                current_digest is not None
                and req.used_match_snapshot_digest
                and hmac.compare_digest(current_digest, req.used_match_snapshot_digest)
            )
            suggestions: dict[str, dict] = {}
            if digest_matches:
                for raw_gid, sugg in req.group_suggestions.items():
                    ns_gid = raw_to_namespaced.get(raw_gid)
                    if not ns_gid or ns_gid in new_labels or sugg.profile_id not in eligible_pids:
                        continue
                    rej_pids = self._rejected_profiles_for_members(
                        target_state, members_by_new_group.get(ns_gid) or [], current_segs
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

    def _allocate_session(self, db, state, settings, epoch, sources, *, from_start):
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
        self.wb.store._put(db, MEETING_KIND, state["meeting_id"], state)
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

    def needs_replay_in(self, db, meeting, seg):
        basis = _segment_basis(seg)
        if (not basis or seg.get("type") != "transcript.final" or seg.get("retracted")
                or seg.get("transcript_disputed") or seg.get("manually_corrected")):
            return False
        state = _get(db, MEETING_KIND, meeting["id"])
        session = self._valid_session(state, self._settings_in(db), basis[0])
        if not session or "drain_until" in session:
            return False
        floor = session["authorized_start_frames"].get(basis[1])
        if floor is None or basis[2] * 16 < floor:
            return False
        result = (state.get("segments") or {}).get(seg["segment_id"]) or {}
        return ((result.get("basis") or _segment_basis(result)) != basis
                or result.get("acoustic_revision", 0) != seg.get("acoustic_revision", 0))

    def reconcile_changed_audio_in(self, db, meeting):
        state = _get(db, MEETING_KIND, meeting["id"])
        if not state:
            return
        state = self._ensure_schema_v3(db, state, persist=False)
        current = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
        self._reconcile_segment_basis(state, current)
        for sid, sample in _all_by_project(db, SAMPLE_KIND, meeting["project_id"]):
            if sample.get("meeting_id") != meeting["id"] or sample.get("state") != "waiting_vault":
                continue
            segment = current.get(sample.get("segment_id"))
            if (not segment or segment.get("transcript_disputed") or _segment_basis(segment) != sample.get("basis")
                    or segment.get("acoustic_revision", 0) != sample.get("acoustic_revision", 0)):
                self._freeze_sample(db, sid, sample)
        state["version"] += 1
        self.wb.store._put(db, MEETING_KIND, meeting["id"], state)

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
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            if not mstate.get("enabled"):
                return {"enabled": False}

            if allocate_session:
                epoch = (meeting.get("capture_epochs") or {}).get(capture_epoch)
                sources = [r["source"] for r in meeting.get("recordings", [])
                           if r.get("epoch") == capture_epoch and r.get("source") in {"microphone", "system"}]
                if (not capture_epoch or meeting.get("state") != "active" or not sources
                        or not epoch or epoch.get("state") != "recording"):
                    return {"enabled": False}
                self._allocate_session(db, mstate, settings, capture_epoch, sources, from_start=False)
            active = self._valid_session(mstate, settings, capture_epoch)
            if not active:
                return {"enabled": False}
            session_id = active["session_id"]
            live_gen = active["live_gen"]

            match_digest, active_samples = self._compute_match_snapshot_digest(
                db, agent["project_id"], owner["id"], settings, mstate
            )
            v_digest, _ = self._compute_vault_cohort_digest(
                db, agent["project_id"], owner["id"], settings
            )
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
                "anchored_groups": self._anchored_raw_by_source(mstate, settings, live_gen_int),
                "active_samples": active_samples if effective_match else [],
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
            if (
                not wb_seg
                or wb_seg.get("meeting_id") != mid
                or wb_seg.get("segment_id") != req.segment_id
                or wb_seg.get("type") != "transcript.final"
                or wb_seg.get("retracted")
                or wb_seg.get("transcript_disputed")
                or _segment_basis(wb_seg) != [req.capture_epoch, req.source, req.audio_start_ms, req.audio_end_ms]
            ):
                return {"accepted": False}
            current_revision = int(wb_seg.get("revision") or 0)
            if req.revision > current_revision:
                return {"accepted": False}

            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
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
                elif self._original_windows(db, mid).get(req.segment_id) != _segment_basis(wb_seg):
                    return {"accepted": False}

            segs_by_id = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
            self._reconcile_segment_basis(mstate, segs_by_id)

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

            def _pop_group_suggestion_everywhere(gid_to_pop: str) -> None:
                mstate["group_suggestions"].pop(gid_to_pop, None)
                for snap in mstate.get("history") or ():
                    snap_suggs = snap.get("group_suggestions")
                    if isinstance(snap_suggs, dict):
                        snap_suggs.pop(gid_to_pop, None)

            ns_prefix = f"L{live_gen}_{track_prefix}_"
            anchored_set = self._anchored_live_groups(mstate, settings, live_gen, track_prefix)
            applied_merged_groups: list[str] = []
            skipped_anchored_merge = False
            if ns_group and req.merged_groups:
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
                        # Evaporated 0-member revision group: safe no-op without tainting skipped_anchored_merge!
                        applied_merged_groups.append(f"{track_prefix}_{raw_old}")
                        continue
                    target_label_pid = ((mstate.get("group_labels") or {}).get(ns_group) or {}).get("profile_id")
                    if target_label_pid and target_label_pid in self._rejected_profiles_for_members(
                        mstate, old_members, segs_by_id
                    ):
                        skipped_anchored_merge = True
                        continue
                    for sid in old_members:
                        mstate["segments"][sid]["group"] = ns_group
                    _pop_group_suggestion_everywhere(ns_old)
                    applied_merged_groups.append(f"{track_prefix}_{raw_old}")

            # Note: NEVER write confirmed_segments here (V1.2 L91 preview-only confirmation law)!
            mstate["segments"][req.segment_id] = {
                "quality": req.quality,
                "group": ns_group,
                "voiced_ms": req.voiced_ms,
                "source": req.source,
                "epoch": req.capture_epoch,
                **_audio_stamp(wb_seg),
                "live_session_id": req.live_session_id,
                "revision": req.revision,
                "audio_start_ms": wb_seg.get("audio_start_ms"),
                "audio_end_ms": wb_seg.get("audio_end_ms"),
                **({"enroll_eligible": req.enroll_eligible} if req.enroll_eligible is not None else {}),
            }

            # Suggestion digest, bimodal withdrawal & span-rejection gating: mismatch strips suggestion only (G4 / G5).
            if ns_group:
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
                            group_members = [
                                sid for sid, info in mstate["segments"].items()
                                if (mstate["segment_overrides"].get(sid, {}).get("manual_group") or info.get("group")) == ns_group
                            ]
                            rej_pids = self._rejected_profiles_for_members(mstate, group_members, segs_by_id)
                            if req.suggested_profile_id not in rej_pids:
                                mstate["group_suggestions"][ns_group] = {
                                    "profile_id": req.suggested_profile_id,
                                    "confidence_band": req.confidence_band or "medium",
                                    "match_snapshot_digest": current_digest,
                                }
                    elif req.clear_group_suggestion and digest_matches and ns_group not in (mstate.get("group_labels") or {}):
                        _pop_group_suggestion_everywhere(ns_group)

                # Always re-verify existing suggestion on ns_group against G5 rejections across combined members!
                existing_sugg = (mstate.get("group_suggestions") or {}).get(ns_group)
                if existing_sugg:
                    combined_members = [
                        sid for sid, info in mstate["segments"].items()
                        if (mstate["segment_overrides"].get(sid, {}).get("manual_group") or info.get("group")) == ns_group
                    ]
                    rej_pids = self._rejected_profiles_for_members(mstate, combined_members, segs_by_id)
                    if existing_sugg.get("profile_id") in rej_pids:
                        _pop_group_suggestion_everywhere(ns_group)

            self._prune_groups(mstate)
            anchored_after = self._anchored_live_groups(mstate, settings, live_gen, track_prefix)
            anchored_raw = sorted(gid[len(ns_prefix):] for gid in anchored_after if gid.startswith(ns_prefix))
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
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

    @app.get("/live/v2/meetings/<mid>/speaker-local")
    def speaker_local_meeting_view(mid):
        return reply(service.meeting_view(owner(), mid))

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
        return reply(service.pending_jobs(native(), heartbeat_job_id=hb_job, heartbeat_claim_token=hb_tok))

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
