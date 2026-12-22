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
import secrets
import time
import unicodedata
from pathlib import Path
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.meeting_archive import final_segments as archive_final_segments
from live.speaker_attribution import LOCAL_CLIENTS, _get
from live.store import require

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
SCHEMA_VERSION = 2
UNAVAILABLE = "本机发言人识别不可用"
DEFAULT_MODEL_GENERATION = "C01E0001-7EAB-44F3-B082-000000008201"


def _clean_display_name(raw: str | None) -> str:
    if not isinstance(raw, str):
        raise ValueError("称呼不能为空")
    text = raw.strip()
    if not text or len(text) > 40 or any(unicodedata.category(c).startswith("C") for c in text):
        raise ValueError("称呼需为 1–40 个有效字符")
    return text


def _all_by_project(db, kind: str, project_id: str) -> list[tuple[str, dict]]:
    rows = db.execute(
        "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=?",
        (kind, project_id),
    )
    return [(k, json.loads(raw)) for k, raw in rows]


def _sha256_json(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class SpeakerLocalSettingsUpdate(Contract):
    enabled: bool
    auto_enable_new_meetings: bool = False
    live_suggestions_enabled: bool = True


class MeetingSpeakerConsent(Contract):
    enabled: bool
    match_enabled: bool | None = None


class MeetingAnalyzeRequest(Contract):
    match_enabled: bool | None = None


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

    @model_validator(mode="after")
    def validate_fields(self):
        if self.action in {"name_group", "name_segment"}:
            self.display_name = _clean_display_name(self.display_name)
        if self.action in {
            "name_group",
            "clear_group",
            "confirm_suggestion",
            "reject_suggestion",
            "confirm_legacy_group",
            "clear_legacy_group",
        }:
            if not self.group_id:
                raise ValueError("需要指定声音组")
            if not self.expected_group_token:
                raise ValueError("缺少声音组状态校验令牌")
        if self.action == "confirm_suggestion":
            if not self.profile_id:
                raise ValueError("确认声纹建议必须指定候选档案")
        if self.action in {"name_segment", "clear_segment", "confirm_legacy_segment", "clear_legacy_segment"}:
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
    profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    display_name: str | None = Field(default=None, max_length=60)
    expiry_days: Literal[30, 90, 180, 365] = 180
    consent_confirmed: Literal[True]

    @model_validator(mode="after")
    def validate_target(self):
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


class NativeAnalyzedSegment(Contract):
    segment_id: str = Field(min_length=1, max_length=240)
    epoch: str | None = Field(default=None, min_length=1, max_length=96)
    source: Literal["microphone", "system", "file", "merged"]
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=7_200_000)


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
    live_session_id: str | None = Field(default=None, pattern=SESSION_ID)
    source: Literal["microphone", "system"]
    segment_id: str = Field(min_length=1, max_length=240)
    revision: int | None = Field(default=None, ge=1)
    audio_start_ms: int | None = Field(default=None, ge=0)
    audio_end_ms: int | None = Field(default=None, ge=0)
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=7_200_000)
    suggested_profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    confidence_band: Literal["high", "medium"] | None = None
    used_match_snapshot_digest: str | None = Field(default=None, max_length=128)


class SpeakerLocalService:
    def __init__(self, wb, now=time.time):
        self.wb = wb
        self.now = now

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
            }
        return {
            "enabled": False,
            "auto_enable_new_meetings": False,
            "live_suggestions_enabled": True,
            "version": 0,
            "match_auth_generation": 1,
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
            }
            self.wb.store._put(db, SETTINGS_KIND, "default", updated)

            project_id = owner["project_id"]
            if not change.enabled:
                # Turning off global switch stops all in-flight analysis/live sessions and cleans up
                # waiting_vault samples via cleanup_pending, while leaving already-active encrypted
                # samples untouched per their retention policy until forgotten/expired.
                for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                    mstate = self._ensure_schema_v2(db, mstate, persist=False)
                    dirty = False
                    job = mstate.get("analysis_job") or {}
                    if job.get("state") in {"queued", "running"}:
                        mstate["analysis_job"] = {"state": "idle"}
                        dirty = True
                    if mstate.get("active_live_session"):
                        mstate["active_live_session"] = None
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
                    mstate = self._ensure_schema_v2(db, mstate, persist=False)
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
            mstate = self._ensure_schema_v2(db, mstate, persist=False)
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
                mstate["active_live_session"] = None
                dirty = True
            if dirty:
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)

    def _meeting(self, db, project_id: str, mid: str) -> dict:
        meeting = _get(db, "wb_meeting", mid)
        require(
            meeting
            and meeting.get("project_id") == project_id
            and meeting.get("state") in {"active", "ended"}
            and meeting.get("mode") != "demo",
            "找不到可处理的会议",
            404,
        )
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

    def _ensure_schema_v2(self, db, mstate: dict, *, persist: bool) -> dict:
        """Idempotently migrate build-82 (v1) meeting speaker states to v2 without promoting tainted labels."""
        if int(mstate.get("schema_version", 1)) >= SCHEMA_VERSION:
            mstate.setdefault("confirmed_segments", {})
            mstate.setdefault("rejection_records", [])
            mstate.setdefault("legacy_review_groups", {})
            mstate.setdefault("legacy_review_segments", {})
            mstate.setdefault("match_gen", 1)
            mstate.setdefault("live_gen", 0)
            mstate.setdefault("analysis_gen", 0)
            mstate.setdefault("active_live_session", None)
            mstate.setdefault("suggestions_stale", False)
            return mstate

        migrated = json.loads(json.dumps(mstate))
        project_id = migrated["project_id"]
        mid = migrated["meeting_id"]
        raw_segs = migrated.get("segments") or {}
        valid_groups = {info.get("group") for info in raw_segs.values() if info.get("group")}

        # Collect every segment that ever had an enrollment sample on this meeting (could be F03 branch B).
        sample_segment_ids = {
            s.get("segment_id")
            for _, s in _all_by_project(db, SAMPLE_KIND, project_id)
            if s.get("meeting_id") == mid and s.get("segment_id")
        }

        new_overrides: dict[str, dict] = {}
        confirmed_segments: dict[str, dict] = {}
        legacy_review_segments: dict[str, dict] = {}
        legacy_review_groups: dict[str, dict] = {}

        # 1. Process single-segment overrides: explicit clears always win; sample-free overrides migrate to confirmed.
        for sid, ov in (migrated.get("segment_overrides") or {}).items():
            if not isinstance(ov, dict):
                continue
            cleaned_ov: dict = {}
            mg = ov.get("manual_group")
            if mg and mg in valid_groups:
                cleaned_ov["manual_group"] = mg
            if ov.get("cleared"):
                cleaned_ov["cleared"] = True
                new_overrides[sid] = cleaned_ov
            elif ov.get("display_name"):
                if sid not in sample_segment_ids:
                    confirmed_segments[sid] = {
                        "display_name": ov["display_name"],
                        "profile_id": ov.get("profile_id"),
                    }
                else:
                    legacy_review_segments[sid] = {
                        "display_name": ov["display_name"],
                        "profile_id": ov.get("profile_id"),
                    }
                if cleaned_ov:
                    new_overrides[sid] = cleaned_ov
            elif cleaned_ov:
                new_overrides[sid] = cleaned_ov

        # 2. Move legacy group_labels out of exportable confirmed layer into legacy_review_groups.
        for gid, lbl in (migrated.get("group_labels") or {}).items():
            if isinstance(lbl, dict) and lbl.get("display_name") and gid in valid_groups:
                legacy_review_groups[gid] = {
                    "display_name": lbl["display_name"],
                    "profile_id": lbl.get("profile_id"),
                }

        # 3. Convert legacy group-keyed rejections into span-backed rejection_records where segments exist.
        rejection_records = []
        legacy_rejected = migrated.get("rejected_suggestions") or {}
        if legacy_rejected:
            segs_by_id = {}
            prefix = mid + ":"
            for (raw_seg,) in db.execute(
                "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?",
                (prefix, mid + ";"),
            ):
                srow = json.loads(raw_seg)
                if srow.get("segment_id"):
                    segs_by_id[srow["segment_id"]] = srow
            for gid, pids in legacy_rejected.items():
                members = [
                    sid for sid, info in raw_segs.items()
                    if (new_overrides.get(sid, {}).get("manual_group") or info.get("group")) == gid
                ]
                spans = []
                for sid in members:
                    srow = segs_by_id.get(sid)
                    if srow and isinstance(srow.get("audio_start_ms"), int) and isinstance(srow.get("audio_end_ms"), int):
                        spans.append({
                            "epoch": srow.get("capture_epoch") or "",
                            "source": srow.get("source") or "",
                            "start_ms": srow["audio_start_ms"],
                            "end_ms": srow["audio_end_ms"],
                        })
                for pid in pids or []:
                    if members or spans:
                        rejection_records.append({"profile_id": pid, "segment_ids": sorted(set(members)), "spans": spans})

        migrated["schema_version"] = SCHEMA_VERSION
        migrated["confirmed_segments"] = confirmed_segments
        migrated["group_labels"] = {}
        migrated["segment_overrides"] = new_overrides
        migrated["group_suggestions"] = {}
        migrated["rejection_records"] = rejection_records
        migrated.pop("rejected_suggestions", None)
        migrated["legacy_review_groups"] = legacy_review_groups
        migrated["legacy_review_segments"] = legacy_review_segments
        # Clear pre-v2 undo stack so clicking undo cannot resurrect unmigrated tainted v1 dictionaries.
        migrated["history"] = []
        migrated.setdefault("match_gen", 1)
        migrated.setdefault("live_gen", 0)
        migrated.setdefault("analysis_gen", 0)
        migrated.setdefault("active_live_session", None)
        migrated.setdefault("suggestions_stale", False)

        if persist:
            self.wb.store._put(db, MEETING_KIND, mid, migrated)
        return migrated

    def _meeting_state_in(self, db, meeting: dict, owner_id: str, settings: dict, *, persist_migration: bool = True) -> dict:
        row = _get(db, MEETING_KIND, meeting["id"])
        if row and row.get("project_id") == meeting["project_id"]:
            return self._ensure_schema_v2(db, row, persist=persist_migration)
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
        for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
            job = mstate.get("analysis_job") or {}
            expired, msg = self._is_job_expired(job, now)
            if expired:
                mstate = self._ensure_schema_v2(db, mstate, persist=False)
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
            for _, mstate in _all_by_project(db, MEETING_KIND, project_id):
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

    @staticmethod
    def _merged_audio_fallback_track(
        meeting: dict,
        seg_epoch: str | None,
        seg_source: str | None,
        output_root: Path,
    ) -> dict | None:
        """Safe single-epoch fallback to `merged_audio` (01-完整会议音频.m4a) when original per-track
        recordings were archived and cleaned from disk. Refuses multi-epoch or alignment-warning merges
        to guarantee 0-based timeline alignment with segment audio_start_ms/audio_end_ms.
        """
        merged = meeting.get("merged_audio") or {}
        if (
            merged.get("state") != "saved"
            or not merged.get("path")
            or int(merged.get("epoch_count") or 0) != 1
            or bool(merged.get("alignment_warning"))
        ):
            return None
        if not seg_epoch or not seg_source:
            return None
        source_ids = merged.get("source_ids") or []
        if f"{seg_epoch}:{seg_source}" not in source_ids:
            return None
        audio_file = (output_root / merged["path"]).resolve()
        try:
            audio_file.relative_to(output_root.resolve())
        except ValueError:
            return None
        if not audio_file.is_file() or audio_file.stat().st_size <= 0:
            return None
        return {
            "id": f"{seg_epoch}:merged",
            "epoch": seg_epoch,
            "source": "merged",
            "state": "saved",
            "path": merged["path"],
            "duration_ms": int(merged.get("duration_ms") or 0),
        }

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

    def _resolve_track_for_segment(self, meeting: dict, seg: dict, tracks: list[dict], output_root: Path) -> dict | None:
        seg_epoch = seg.get("capture_epoch")
        seg_source = seg.get("source")
        chosen = None
        for rec in tracks:
            if rec.get("epoch") == seg_epoch and rec.get("source") == seg_source:
                chosen = rec
                break
        if chosen is None and meeting.get("input_kind") == "audio_file" and seg_source == "file" and tracks:
            chosen = tracks[0]
        if chosen and chosen.get("path"):
            audio_file = (output_root / chosen["path"]).resolve()
            try:
                audio_file.relative_to(output_root.resolve())
                if audio_file.is_file() and audio_file.stat().st_size > 0:
                    return chosen
            except ValueError:
                pass
        return self._merged_audio_fallback_track(meeting, seg_epoch, seg_source, output_root)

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
        if info and info.get("quality") == "overlap":
            return False
        if chosen.get("source") == "merged":
            # Merged audio mixes microphone + system. Unless LS-EEND already confirmed non-overlap
            # directly on source=="merged", refuse enrolling windows that overlap another track's segment.
            if not (info and info.get("source") == "merged" and info.get("quality") != "overlap"):
                if cls._has_cross_source_overlap(seg, all_segs):
                    return False
        return True

    def _resolve_segment_audio(self, meeting: dict, seg: dict) -> tuple[str, int, int, str]:
        start_ms = seg.get("audio_start_ms")
        end_ms = seg.get("audio_end_ms")
        require(
            isinstance(start_ms, int) and isinstance(end_ms, int) and 0 <= start_ms < end_ms,
            "该发言没有有效的原音时间区间",
            409,
        )
        duration = end_ms - start_ms
        require(duration >= 2500, "所选发言不足 2.5 秒，请选择更长且清晰的单人原话登记声纹", 409)
        clamped_end = min(end_ms, start_ms + 10_000)

        tracks = self._saved_tracks(meeting)
        output_root = Path(self.wb.writer_for(meeting).root)
        chosen = self._resolve_track_for_segment(meeting, seg, tracks, output_root)
        require(chosen and chosen.get("path"), "找不到该发言对应的本机已保存原音文件，请先结束本轮录音后再登记声纹", 409)
        return str(chosen["path"]), start_ms, clamped_end, str(chosen.get("source") or "")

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
            return {"profiles": out}

    def enroll_profile(self, actor: dict, req: ProfileEnrollRequest) -> dict:
        """Pure voiceprint enrollment: creates/updates profile and queues waiting_vault sample ONLY.
        Zero implicit mutation of current meeting group_labels or segment_overrides (F03 / R03).
        """
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            meeting = self._meeting(db, owner["project_id"], req.meeting_id)
            seg = _get(db, "wb_segment", f"{req.meeting_id}:{req.segment_id}")
            require(
                seg
                and seg.get("meeting_id") == req.meeting_id
                and seg.get("type") == "transcript.final"
                and not seg.get("retracted")
                and not seg.get("transcript_disputed"),
                "找不到可登记声纹的稳定原话",
                404,
            )
            audio_path, start_ms, end_ms, chosen_source = self._resolve_segment_audio(meeting, seg)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=False)
            seg_info = (mstate.get("segments") or {}).get(req.segment_id)
            require(
                not seg_info or seg_info.get("quality") != "overlap",
                "多人同时发言的片段不能用于登记声纹，请选择清晰单人原话",
                409,
            )
            if chosen_source == "merged" and not (
                seg_info and seg_info.get("source") == "merged" and seg_info.get("quality") != "overlap"
            ):
                all_segs = self._meeting_segments(db, meeting)
                require(
                    not self._has_cross_source_overlap(seg, all_segs),
                    "合轨归档音频的该时段存在跨声道重叠发言，请先执行「本机分析发言人」或改选单人清晰原话",
                    409,
                )
            now = self.now()
            project_id = owner["project_id"]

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
                if req.display_name and req.display_name != profile["display_name"]:
                    profile["display_name"] = req.display_name
                profile["version"] = int(profile.get("version", 1)) + 1
                profile["updated_at"] = now
            else:
                active_profiles = [
                    p for _, p in _all_by_project(db, PROFILE_KIND, project_id)
                    if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
                ]
                require(len(active_profiles) < MAX_PROFILES, f"本机声纹档案最多支持 {MAX_PROFILES} 位发言人", 409)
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

            existing_samples = [
                s for _, s in _all_by_project(db, SAMPLE_KIND, project_id)
                if s.get("owner_id") == owner["id"]
            ]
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
                "audio_path": audio_path,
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

    def _project_meeting_view(
        self,
        db,
        owner: dict,
        meeting: dict,
        settings: dict,
        *,
        persist_migration: bool = False,
    ) -> dict:
        mstate = self._meeting_state_in(db, meeting, owner["id"], settings, persist_migration=persist_migration)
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
        all_segs = self._meeting_segments(db, meeting)
        segs_by_id = {s["segment_id"]: s for s in all_segs}
        output_root = Path(self.wb.writer_for(meeting).root)
        has_timed_segs = any(
            isinstance(s.get("audio_start_ms"), int) and isinstance(s.get("audio_end_ms"), int)
            and 0 <= s["audio_start_ms"] < s["audio_end_ms"]
            for s in all_segs
        )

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
        for idx_seg, seg in enumerate(all_segs):
            sid = seg["segment_id"]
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

        for seg in all_segs:
            sid = seg["segment_id"]
            info = raw_segs.get(sid)
            override = seg_overrides.get(sid) or {}
            conf = confirmed_segs.get(sid)
            leg_seg = legacy_segs.get(sid)
            start_ms = seg.get("audio_start_ms")
            end_ms = seg.get("audio_end_ms")
            chosen_track = (
                self._resolve_track_for_segment(meeting, seg, tracks, output_root)
                if tracks and isinstance(start_ms, int) and isinstance(end_ms, int) and end_ms - start_ms >= 2500
                else None
            )
            can_enroll = self._can_enroll_on_track(chosen_track, info, seg, all_segs)
            if not info and not override and not conf and not leg_seg:
                continue

            quality = (info or {}).get("quality", "speech" if (override or conf or leg_seg) else "unresolved")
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
                    "legacy_review_name": name,
                    "legacy_review_profile_id": pid,
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
                if gid:
                    group_legacy_counts[gid] += 1
            elif gid:
                glbl = group_labels.get(gid)
                lgrp = legacy_groups.get(gid)
                vsugg = valid_sugg_by_group.get(gid)
                if glbl and glbl.get("display_name"):
                    # Strict V1.2 L91: utterance was NOT in confirmed_segments -> tentative_group, never confirmed!
                    name, pid, _ = _resolve_name(glbl)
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
                "bounds": [start_ms, end_ms],
                "state": entry["state"],
                "group": entry.get("group"),
                "display_name": entry.get("display_name"),
                "profile_id": entry.get("profile_id"),
                "tentative": entry.get("tentative_display_name"),
                "legacy": entry.get("legacy_review_name"),
                "suggested": [entry.get("suggested_profile_id"), entry.get("suggested_name")],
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
            member_fingerprints = []
            for sid in sorted(members):
                srow = segs_by_id.get(sid) or {}
                sv = seg_view.get(sid) or {}
                member_fingerprints.append([
                    sid,
                    srow.get("audio_start_ms"),
                    srow.get("audio_end_ms"),
                    sv.get("state"),
                    sv.get("display_name"),
                    sv.get("profile_id"),
                    sv.get("tentative_display_name"),
                    sv.get("legacy_review_name"),
                ])

            label_name, label_pid, label_pver = _resolve_name(glbl)
            leg_name, leg_pid, leg_pver = _resolve_name(lgrp)

            group_state_token = _sha256_json({
                "mid": meeting["id"],
                "gid": gid,
                "members": member_fingerprints,
                "label": [label_name, label_pid, label_pver, bool(glbl and glbl.get("confirmed"))],
                "legacy": [leg_name, leg_pid, leg_pver],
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

        return {
            "schema_version": SCHEMA_VERSION,
            "feature_enabled": settings["enabled"],
            "enabled": bool(mstate.get("enabled", False)),
            "match_enabled": bool(mstate.get("match_enabled", True)),
            "version": int(mstate.get("version", 0)),
            "can_analyze": bool(tracks and has_timed_segs),
            "analysis": public_job,
            "groups": groups_out,
            "segments": seg_view,
            "can_undo": bool(mstate.get("history")),
            "active_profile_count": len(eligible_profile_ids),
            "suggestions_stale": has_stale_raw_sugg,
        }

    def meeting_view(self, actor: dict, mid: str) -> dict:
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            return self._project_meeting_view(db, owner, meeting, settings, persist_migration=False)

    def set_meeting_consent(self, actor: dict, mid: str, req: MeetingSpeakerConsent) -> dict:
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
            if req.match_enabled is not None:
                mstate["match_enabled"] = req.match_enabled
            if prev_enabled != mstate["enabled"] or prev_match != mstate["match_enabled"]:
                mstate["match_gen"] = int(mstate.get("match_gen", 1)) + 1
            if not req.enabled:
                mstate["analysis_job"] = {"state": "idle"}
                mstate["active_live_session"] = None
                mstate["group_suggestions"] = {}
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
        timed = [
            s for s in segs
            if isinstance(s.get("audio_start_ms"), int) and isinstance(s.get("audio_end_ms"), int)
            and 0 <= s["audio_start_ms"] < s["audio_end_ms"]
        ]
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

        for s in timed:
            chosen = self._resolve_track_for_segment(meeting, s, tracks, output_root)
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
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            self._sweep_stale_analysis_jobs_in(db, owner["project_id"])
            settings = self._settings_in(db)
            require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            meeting = self._meeting(db, owner["project_id"], mid)
            # Pre-flight validate all timed segments + track readability before queuing!
            self._build_analysis_manifest(db, meeting)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            cur_job = mstate.get("analysis_job") or {}
            require(cur_job.get("state") not in {"queued", "running"}, "本场发言人分析正在进行中，请稍候", 409)
            now = self.now()
            job_id = secrets.token_hex(16)
            mstate["enabled"] = True
            if req.match_enabled is not None:
                if bool(mstate.get("match_enabled", True)) != req.match_enabled:
                    mstate["match_gen"] = int(mstate.get("match_gen", 1)) + 1
                mstate["match_enabled"] = req.match_enabled
            mstate["analysis_job"] = {
                "job_id": job_id,
                "state": "queued",
                "updated_at": now,
                "queued_expires_at": now + QUEUED_JOB_TTL_SECONDS,
                "attempt": int(cur_job.get("attempt", 0)) + 1,
                "error": None,
            }
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

    def apply_label(self, actor: dict, mid: str, req: MeetingLabelAction) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            self._sweep_expired_samples(db, owner["project_id"])
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)

            if req.action == "undo":
                history = mstate.get("history") or []
                require(bool(history), "没有可撤销的发言人标注操作", 409)
                prev = history.pop()
                mstate["group_labels"] = prev.get("group_labels") or {}
                mstate["confirmed_segments"] = prev.get("confirmed_segments") or {}
                mstate["segment_overrides"] = prev.get("segment_overrides") or {}
                mstate["rejection_records"] = prev.get("rejection_records") or []
                mstate["legacy_review_groups"] = prev.get("legacy_review_groups") or {}
                mstate["legacy_review_segments"] = prev.get("legacy_review_segments") or {}
                # Never resurrect invalidated suggestions on undo: re-filter by current_digest!
                current_digest, _ = self._compute_match_snapshot_digest(
                    db, owner["project_id"], owner["id"], settings, mstate
                )
                restored_suggs = prev.get("group_suggestions") or {}
                if current_digest:
                    mstate["group_suggestions"] = {
                        gid: s for gid, s in restored_suggs.items()
                        if s.get("match_snapshot_digest") == current_digest
                    }
                else:
                    mstate["group_suggestions"] = {}
                mstate["history"] = history
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)
                return self._project_meeting_view(db, owner, meeting, settings)

            # Project current authoritative view to validate full-state concurrency tokens (G5 / R05).
            cur_view = self._project_meeting_view(db, owner, meeting, settings)
            groups_by_id = {g["group_id"]: g for g in cur_view["groups"]}
            seg_view = cur_view["segments"]
            all_segs = self._meeting_segments(db, meeting)
            segs_by_id = {s["segment_id"]: s for s in all_segs}

            def _group_members(gid: str) -> list[str]:
                return [sid for sid, sv in seg_view.items() if sv.get("group") == gid]

            def _require_group_token(gid: str, expected: str | None) -> dict:
                gobj = groups_by_id.get(gid)
                require(gobj is not None, "找不到目标声音组，请刷新后重试", 409, code="speaker_state_conflict")
                require(
                    expected is not None and hmac.compare_digest(gobj["group_state_token"], expected),
                    "发言人分组或档案刚更新，已刷新最新状态，请重新确认",
                    409,
                    code="speaker_state_conflict",
                )
                return gobj

            def _require_segment_token(sid: str, expected: str | None) -> None:
                require(sid in segs_by_id, "找不到目标发言段落", 404)
                sv = seg_view.get(sid)
                if sv is not None:
                    actual_tok = sv["segment_state_token"]
                else:
                    srow = segs_by_id[sid]
                    actual_tok = _sha256_json({
                        "mid": meeting["id"],
                        "sid": sid,
                        "bounds": [srow.get("audio_start_ms"), srow.get("audio_end_ms")],
                        "state": "unresolved",
                        "group": None,
                        "display_name": None,
                        "profile_id": None,
                        "tentative": None,
                        "legacy": None,
                        "suggested": [None, None],
                    })[:24]
                require(
                    expected is not None and hmac.compare_digest(actual_tok, expected),
                    "该句发言人状态已更新，请刷新后重试",
                    409,
                    code="speaker_state_conflict",
                )

            # Validate tokens BEFORE taking undo snapshot or mutating.
            if req.action in {
                "name_group",
                "clear_group",
                "confirm_suggestion",
                "reject_suggestion",
                "confirm_legacy_group",
                "clear_legacy_group",
            }:
                gobj = _require_group_token(req.group_id, req.expected_group_token)
            elif req.action == "merge_groups":
                _require_group_token(req.group_id, req.expected_group_token)
                _require_group_token(req.target_group_id, req.expected_target_group_token)
            elif req.action in {"name_segment", "clear_segment", "confirm_legacy_segment", "clear_legacy_segment"}:
                _require_segment_token(req.segment_id, req.expected_segment_token)

            # Additional pre-mutation validation for confirm_suggestion & legacy actions.
            if req.action == "confirm_suggestion":
                gid = req.group_id
                current_digest, active_samples = self._compute_match_snapshot_digest(
                    db, owner["project_id"], owner["id"], settings, mstate
                )
                eligible_pids = {s["profile_id"] for s in active_samples}
                sugg = (mstate.get("group_suggestions") or {}).get(gid)
                require(
                    sugg
                    and current_digest is not None
                    and sugg.get("match_snapshot_digest") == current_digest
                    and sugg.get("profile_id") == req.profile_id
                    and req.profile_id in eligible_pids,
                    "声纹建议已失效或已变更，请刷新后重试",
                    409,
                    code="speaker_state_conflict",
                )
                prof = _get(db, PROFILE_KIND, req.profile_id)
                require(
                    prof and prof.get("project_id") == owner["project_id"] and prof.get("state") == "active",
                    "建议对应的声纹档案已停用或删除",
                    409,
                )

            # Save complete undo snapshot before mutating.
            snap = {
                "group_labels": json.loads(json.dumps(mstate.get("group_labels") or {})),
                "confirmed_segments": json.loads(json.dumps(mstate.get("confirmed_segments") or {})),
                "segment_overrides": json.loads(json.dumps(mstate.get("segment_overrides") or {})),
                "group_suggestions": json.loads(json.dumps(mstate.get("group_suggestions") or {})),
                "rejection_records": json.loads(json.dumps(mstate.get("rejection_records") or [])),
                "legacy_review_groups": json.loads(json.dumps(mstate.get("legacy_review_groups") or {})),
                "legacy_review_segments": json.loads(json.dumps(mstate.get("legacy_review_segments") or {})),
            }
            history = list(mstate.get("history") or [])
            history.append(snap)
            if len(history) > MAX_UNDO_HISTORY:
                history = history[-MAX_UNDO_HISTORY:]
            mstate["history"] = history
            mstate["enabled"] = True

            if req.action == "name_group":
                gid = req.group_id
                bound_pid = None
                if req.profile_id:
                    prof = _get(db, PROFILE_KIND, req.profile_id)
                    require(
                        prof
                        and prof.get("project_id") == owner["project_id"]
                        and prof.get("owner_id") == owner["id"]
                        and prof.get("state") != "forgotten",
                        "找不到目标声纹档案",
                        404,
                    )
                    bound_pid = req.profile_id
                mstate["group_labels"][gid] = {
                    "display_name": req.display_name,
                    "confirmed": True,
                    "profile_id": bound_pid,
                }
                mstate["group_suggestions"].pop(gid, None)
                mstate["legacy_review_groups"].pop(gid, None)
                # Write confirmed_segments ONLY for the exact currently previewed members of gid (G1).
                for sid in _group_members(gid):
                    ov = mstate["segment_overrides"].get(sid) or {}
                    if ov.get("display_name"):
                        continue
                    if ov.get("cleared"):
                        ov = dict(ov)
                        ov.pop("cleared", None)
                        if ov:
                            mstate["segment_overrides"][sid] = ov
                        else:
                            mstate["segment_overrides"].pop(sid, None)
                    mstate["legacy_review_segments"].pop(sid, None)
                    mstate["confirmed_segments"][sid] = {
                        "display_name": req.display_name,
                        "profile_id": bound_pid,
                    }

            elif req.action == "name_segment":
                sid = req.segment_id
                ov = dict(mstate["segment_overrides"].get(sid) or {})
                ov.pop("cleared", None)
                ov["display_name"] = req.display_name
                if req.profile_id:
                    ov["profile_id"] = req.profile_id
                mstate["segment_overrides"][sid] = ov
                mstate["confirmed_segments"][sid] = {
                    "display_name": req.display_name,
                    "profile_id": req.profile_id,
                }
                mstate["legacy_review_segments"].pop(sid, None)

            elif req.action == "clear_group":
                gid = req.group_id
                mstate["group_labels"].pop(gid, None)
                mstate["legacy_review_groups"].pop(gid, None)
                for sid in _group_members(gid):
                    mstate["confirmed_segments"].pop(sid, None)
                    mstate["legacy_review_segments"].pop(sid, None)
                    ov = mstate["segment_overrides"].get(sid)
                    if ov and ov.get("display_name"):
                        new_ov = dict(ov)
                        new_ov.pop("display_name", None)
                        new_ov.pop("profile_id", None)
                        if new_ov:
                            mstate["segment_overrides"][sid] = new_ov
                        else:
                            mstate["segment_overrides"].pop(sid, None)

            elif req.action == "clear_segment":
                sid = req.segment_id
                ov = dict(mstate["segment_overrides"].get(sid) or {})
                ov.pop("display_name", None)
                ov.pop("profile_id", None)
                ov["cleared"] = True
                mstate["segment_overrides"][sid] = ov
                mstate["confirmed_segments"].pop(sid, None)
                mstate["legacy_review_segments"].pop(sid, None)

            elif req.action == "merge_groups":
                src_g = req.group_id
                dst_g = req.target_group_id
                src_members = _group_members(src_g)
                for sid in src_members:
                    ov = dict(mstate["segment_overrides"].get(sid) or {})
                    ov["manual_group"] = dst_g
                    mstate["segment_overrides"][sid] = ov
                # Do NOT silently fabricate confirmed_segments for unconfirmed src_members (G1);
                # if dst_g has a group_label, unconfirmed src_members appear as tentative_group for 1-click confirm.
                mstate["group_labels"].pop(src_g, None)
                mstate["group_suggestions"].pop(src_g, None)
                mstate["legacy_review_groups"].pop(src_g, None)

            elif req.action == "confirm_suggestion":
                gid = req.group_id
                pid = req.profile_id
                prof = _get(db, PROFILE_KIND, pid)
                mstate["group_labels"][gid] = {
                    "display_name": prof["display_name"],
                    "confirmed": True,
                    "profile_id": pid,
                }
                mstate["group_suggestions"].pop(gid, None)
                mstate["legacy_review_groups"].pop(gid, None)
                for sid in _group_members(gid):
                    ov = mstate["segment_overrides"].get(sid) or {}
                    if ov.get("display_name") or ov.get("cleared"):
                        continue
                    mstate["legacy_review_segments"].pop(sid, None)
                    mstate["confirmed_segments"][sid] = {
                        "display_name": prof["display_name"],
                        "profile_id": pid,
                    }

            elif req.action == "reject_suggestion":
                gid = req.group_id
                sugg = (mstate.get("group_suggestions") or {}).get(gid)
                pid = req.profile_id or (sugg or {}).get("profile_id")
                if pid:
                    members = _group_members(gid)
                    spans = []
                    for sid in members:
                        srow = segs_by_id.get(sid)
                        if srow and isinstance(srow.get("audio_start_ms"), int) and isinstance(srow.get("audio_end_ms"), int):
                            spans.append({
                                "epoch": srow.get("capture_epoch") or "",
                                "source": srow.get("source") or "",
                                "start_ms": srow["audio_start_ms"],
                                "end_ms": srow["audio_end_ms"],
                            })
                    records = list(mstate.get("rejection_records") or [])
                    records.append({
                        "profile_id": pid,
                        "segment_ids": sorted(set(members)),
                        "spans": spans,
                    })
                    mstate["rejection_records"] = records
                mstate["group_suggestions"].pop(gid, None)

            elif req.action == "confirm_legacy_group":
                gid = req.group_id
                lgrp = (mstate.get("legacy_review_groups") or {}).pop(gid, None)
                require(lgrp and lgrp.get("display_name"), "找不到待复核的历史分组标注", 409)
                mstate["group_labels"][gid] = {
                    "display_name": lgrp["display_name"],
                    "confirmed": True,
                    "profile_id": lgrp.get("profile_id"),
                }
                for sid in _group_members(gid):
                    ov = mstate["segment_overrides"].get(sid) or {}
                    if ov.get("cleared") or ov.get("display_name"):
                        continue
                    mstate["legacy_review_segments"].pop(sid, None)
                    mstate["confirmed_segments"][sid] = {
                        "display_name": lgrp["display_name"],
                        "profile_id": lgrp.get("profile_id"),
                    }

            elif req.action == "clear_legacy_group":
                gid = req.group_id
                mstate["legacy_review_groups"].pop(gid, None)

            elif req.action == "confirm_legacy_segment":
                sid = req.segment_id
                lseg = (mstate.get("legacy_review_segments") or {}).pop(sid, None)
                require(lseg and lseg.get("display_name"), "找不到待复核的历史单句标注", 409)
                mstate["confirmed_segments"][sid] = {
                    "display_name": lseg["display_name"],
                    "profile_id": lseg.get("profile_id"),
                }

            elif req.action == "clear_legacy_segment":
                sid = req.segment_id
                mstate["legacy_review_segments"].pop(sid, None)

            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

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
                if s.get("state") == "cleanup_pending":
                    raw_removals.append((float(s.get("last_attempt_at") or 0.0), sid, s))
                elif settings["enabled"] and s.get("state") == "waiting_vault" and s.get("audio_path"):
                    sample_root = s.get("output_root")
                    if not sample_root and s.get("meeting_id"):
                        src_meeting = _get(db, "wb_meeting", s["meeting_id"])
                        if src_meeting:
                            sample_root = str(self.wb.writer_for(src_meeting).root)
                    enrollments.append({
                        "sample_id": sid,
                        "profile_id": s["profile_id"],
                        "sample_version": int(s.get("version", 1)),
                        "output_root": sample_root or str(self.wb.output_root),
                        "audio_path": s["audio_path"],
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
                for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                    if mstate.get("owner_id") != owner["id"]:
                        continue
                    mstate = self._ensure_schema_v2(db, mstate, persist=False)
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
                    if mstate.get("active_live_session"):
                        mdigest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, mstate)
                        active_live_sessions[mid] = {
                            "session_id": mstate["active_live_session"].get("session_id"),
                            "match_enabled": bool(mstate.get("match_enabled", True)),
                            "match_snapshot_digest": mdigest,
                        }

            global_digest, _ = self._compute_match_snapshot_digest(db, project_id, owner["id"], settings, None)
            return {
                "project_id": project_id,
                "owner_id": owner["id"],
                "feature_enabled": settings["enabled"],
                "live_suggestions_enabled": settings["live_suggestions_enabled"],
                "match_auth_generation": settings["match_auth_generation"],
                "match_snapshot_digest": global_digest,
                "active_analysis_job_id": active_analysis_job_id,
                "active_claim_token": active_claim_token,
                "active_live_sessions": active_live_sessions,
                "removals": removals,
                "enrollments": enrollments[:10],
                "analyses": analyses[:5],
            }

    def heartbeat_analysis(self, actor: dict, job_id: str, req: NativeAnalyzeHeartbeat) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            settings = self._settings_in(db)
            require(settings["enabled"], "本机发言人识别已关闭", 409)
            now = self.now()
            self._sweep_stale_analysis_jobs_in(db, agent["project_id"])
            for mid, mstate in _all_by_project(db, MEETING_KIND, agent["project_id"]):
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
                    "meeting_id": sample["meeting_id"],
                    "version": req.sample_version + 1,
                    "state": "removed",
                }
            elif req.outcome == "active":
                require(sample.get("state") == "waiting_vault" and req.model_generation, "样本状态或模型标识不符", 409)
                settings = self._settings_in(db)
                require(settings["enabled"], "本机发言人识别已关闭", 409)
                sample["state"] = "active"
                sample["model_generation"] = req.model_generation.upper()
                if req.voiced_ms is not None:
                    sample["voiced_ms"] = req.voiced_ms
                sample["error"] = None
                sample["version"] = req.sample_version + 1
                bump_auth = True
            elif req.outcome == "failed":
                require(sample.get("state") == "waiting_vault", "样本状态不符", 409)
                sample["state"] = "failed"
                sample["error"] = req.error or "声纹提取失败"
                sample["version"] = req.sample_version + 1
            self.wb.store._put(db, SAMPLE_KIND, sid, sample)
            if bump_auth:
                self._bump_match_auth_generation(db)
            return {"sample_id": sid, "state": sample["state"]}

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
                    target_state = self._ensure_schema_v2(db, mstate, persist=False)
                    break
            require(target_mid and target_state, "找不到待分析任务", 404)
            require(target_state.get("enabled"), "本场发言人识别已关闭", 409)
            meeting = self._meeting(db, agent["project_id"], target_mid)
            tracks_wire, expected_segments, total_duration_s = self._build_analysis_manifest(db, meeting)

            now = self.now()
            claim_token = secrets.token_hex(16)
            match_digest, active_samples = self._compute_match_snapshot_digest(
                db, agent["project_id"], owner["id"], settings, target_state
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
                    target_state = self._ensure_schema_v2(db, mstate, persist=False)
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

            # Increment analysis_gen so offline group IDs never collide with prior runs or live groups (R04).
            next_gen = int(target_state.get("analysis_gen", 0)) + 1
            target_state["analysis_gen"] = next_gen
            raw_to_namespaced: dict[str, str] = {}

            # Preserve segments created AFTER claim_analysis (not in expected_segments), and skip
            # segments that were retracted or had their audio interval changed mid-analysis.
            meeting = self._meeting(db, agent["project_id"], target_mid)
            current_segs = {s["segment_id"]: s for s in self._meeting_segments(db, meeting)}
            merged_seg_map: dict[str, dict] = {
                sid: info for sid, info in (target_state.get("segments") or {}).items()
                if sid not in expected_segments and sid in current_segs
            }
            for row in req.segments:
                cur_s = current_segs.get(row.segment_id)
                exp = expected_segments[row.segment_id]
                if (
                    cur_s is None
                    or cur_s.get("audio_start_ms") != exp["start_ms"]
                    or cur_s.get("audio_end_ms") != exp["end_ms"]
                ):
                    continue
                ns_group = None
                if row.group:
                    ns_group = raw_to_namespaced.setdefault(row.group, f"A_{next_gen}_{row.group}")
                merged_seg_map[row.segment_id] = {
                    "quality": row.quality,
                    "group": ns_group,
                    "voiced_ms": row.voiced_ms,
                    "source": row.source,
                    "epoch": exp["epoch"],
                }

            target_state["segments"] = merged_seg_map
            valid_groups = {info.get("group") for info in merged_seg_map.values() if info.get("group")}

            # Strip orphaned manual_group overrides pointing to previous-generation groups (F04 / G1).
            cleaned_overrides: dict[str, dict] = {}
            for sid, ov in (target_state.get("segment_overrides") or {}).items():
                if not isinstance(ov, dict):
                    continue
                copy_ov = dict(ov)
                if copy_ov.get("manual_group") and copy_ov["manual_group"] not in valid_groups:
                    copy_ov.pop("manual_group", None)
                if copy_ov:
                    cleaned_overrides[sid] = copy_ov
            target_state["segment_overrides"] = cleaned_overrides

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

            # Drop legacy review items for groups that no longer exist.
            target_state["legacy_review_groups"] = {
                gid: lbl for gid, lbl in (target_state.get("legacy_review_groups") or {}).items()
                if gid in valid_groups
            }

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

            session_id = (mstate.get("active_live_session") or {}).get("session_id")
            live_gen = int(mstate.get("live_gen", 0))
            if allocate_session or not session_id:
                live_gen += 1
                session_id = f"ls_{live_gen}_{secrets.token_hex(6)}"
                mstate["live_gen"] = live_gen
                mstate["active_live_session"] = {
                    "session_id": session_id,
                    "live_gen": live_gen,
                    "capture_epoch": capture_epoch or "",
                    "started_at": self.now(),
                }
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)

            match_digest, active_samples = self._compute_match_snapshot_digest(
                db, agent["project_id"], owner["id"], settings, mstate
            )
            effective_match = bool(
                settings["live_suggestions_enabled"] and mstate.get("match_enabled", True) and match_digest is not None
            )
            return {
                "enabled": True,
                "project_id": agent["project_id"],
                "owner_id": owner["id"],
                "live_session_id": session_id,
                "live_gen": live_gen,
                "match_enabled": effective_match,
                "match_snapshot_digest": match_digest,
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

            # Verify canonical wb_segment exists, is final, not retracted/disputed, and matches track & bounds (F01 / G1).
            wb_seg = _get(db, "wb_segment", f"{mid}:{req.segment_id}")
            if (
                not wb_seg
                or wb_seg.get("meeting_id") != mid
                or wb_seg.get("type") != "transcript.final"
                or wb_seg.get("retracted")
                or wb_seg.get("transcript_disputed")
                or wb_seg.get("capture_epoch") != req.capture_epoch
                or wb_seg.get("source") != req.source
            ):
                return {"accepted": False}
            if req.audio_start_ms is not None and wb_seg.get("audio_start_ms") != req.audio_start_ms:
                return {"accepted": False}
            if req.audio_end_ms is not None and wb_seg.get("audio_end_ms") != req.audio_end_ms:
                return {"accepted": False}

            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            if not mstate.get("enabled"):
                return {"accepted": False}

            active_sess = mstate.get("active_live_session") or {}
            if req.live_session_id and active_sess.get("session_id"):
                if req.live_session_id != active_sess.get("session_id"):
                    return {"accepted": False}

            # Never let a late unresolved result downgrade an existing speech/overlap for the exact same audio window (G1 / Blind Spot 4).
            existing = (mstate.get("segments") or {}).get(req.segment_id)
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
                    ns_group = req.group
                else:
                    clean_raw = req.group
                    if clean_raw.startswith(("m_", "s_")):
                        clean_raw = clean_raw[2:]
                    ns_group = f"L{live_gen}_{track_prefix}_{clean_raw}"

            # Note: NEVER write confirmed_segments here (V1.2 L91 preview-only confirmation law)!
            mstate["segments"][req.segment_id] = {
                "quality": req.quality,
                "group": ns_group,
                "voiced_ms": req.voiced_ms,
                "source": req.source,
                "epoch": req.capture_epoch,
                "live_session_id": req.live_session_id or active_sess.get("session_id"),
                "revision": int(req.revision or wb_seg.get("revision") or 1),
                "audio_start_ms": wb_seg.get("audio_start_ms"),
                "audio_end_ms": wb_seg.get("audio_end_ms"),
            }

            # Suggestion digest & span-rejection gating: mismatch strips suggestion only, preserving anonymous group (G4).
            if ns_group and req.suggested_profile_id:
                current_digest, active_samples = self._compute_match_snapshot_digest(
                    db, agent["project_id"], owner["id"], settings, mstate
                )
                eligible_pids = {s["profile_id"] for s in active_samples}
                digest_ok = bool(
                    current_digest is not None
                    and req.used_match_snapshot_digest
                    and hmac.compare_digest(current_digest, req.used_match_snapshot_digest)
                    and req.suggested_profile_id in eligible_pids
                )
                if digest_ok and ns_group not in (mstate.get("group_labels") or {}):
                    all_segs = self._meeting_segments(db, meeting)
                    segs_by_id = {s["segment_id"]: s for s in all_segs}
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

            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return {"accepted": True, "group": ns_group}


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

    @app.post("/internal/live/v2/speaker-local/samples/<sid>/receipt")
    def speaker_local_internal_sample_receipt(sid):
        require(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid), UNAVAILABLE, 404)
        return reply(service.sample_receipt(native(), sid, body(NativeSampleReceipt)))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/claim")
    def speaker_local_internal_analyze_claim(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.claim_analysis(native(), job_id))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/heartbeat")
    def speaker_local_internal_analyze_heartbeat(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.heartbeat_analysis(native(), job_id, body(NativeAnalyzeHeartbeat)))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/complete")
    def speaker_local_internal_analyze_complete(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.complete_analysis(native(), job_id, body(NativeAnalyzeComplete)))

    @app.get("/internal/live/v2/meetings/<mid>/speaker-local/live-config")
    def speaker_local_internal_live_config(mid):
        alloc = request.args.get("allocate_session") in {"1", "true", "yes"}
        epoch = request.args.get("capture_epoch")
        return reply(service.live_config(native(), mid, allocate_session=alloc, capture_epoch=epoch))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-local/live-segment")
    def speaker_local_internal_live_segment(mid):
        return reply(service.ingest_live_segment(native(), mid, body(NativeLiveSegment)))

    return service
