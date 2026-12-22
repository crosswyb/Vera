"""Production local-only speaker diarization and voiceprint recognition metadata service.

Privacy & architecture invariants:
- Strictly local loopback owner/agent boundary; never sends audio or voiceprint templates over HTTP.
- Default OFF (explicit owner opt-in required).
- Suggestion-only voiceprint matching: suggestions never auto-confirm and never mutate canonical
  anonymous wb_segment rows, summaries, search/Ask LLM context, or default exports.
- Native DesktopHost + SpeakerWorker own all CoreML inference, AES-GCM SpeakerVault blobs, and
  Keychain keys. Python stores only opaque profile/sample/group metadata and owner-confirmed labels.
"""

from __future__ import annotations

import hmac
import json
import secrets
import time
import unicodedata
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.speaker_attribution import LOCAL_CLIENTS, _get
from live.store import LiveError, require

SETTINGS_KIND = "wb_voice_local_settings"
MEETING_KIND = "wb_voice_local_meeting"
PROFILE_KIND = "wb_voice_local_profile"
SAMPLE_KIND = "wb_voice_local_sample"

OPAQUE_ID = r"^[a-f0-9]{32}$"
GROUP_ID = r"^(?:[ms]_)?g[1-9][0-9]{0,3}$"
UUID_RE = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"

DAY_SECONDS = 86400
MAX_PROFILES = 30
MAX_SAMPLES_PER_PROFILE = 10
MAX_UNDO_HISTORY = 20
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
        "undo",
    ]
    group_id: str | None = Field(default=None, pattern=GROUP_ID)
    target_group_id: str | None = Field(default=None, pattern=GROUP_ID)
    segment_id: str | None = Field(default=None, min_length=1, max_length=240)
    display_name: str | None = Field(default=None, max_length=60)
    profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)

    @model_validator(mode="after")
    def validate_fields(self):
        if self.action in {"name_group", "name_segment"}:
            self.display_name = _clean_display_name(self.display_name)
        if self.action in {"name_group", "clear_group", "confirm_suggestion", "reject_suggestion"}:
            if not self.group_id:
                raise ValueError("需要指定声音组")
        if self.action in {"name_segment", "clear_segment"}:
            if not self.segment_id:
                raise ValueError("需要指定发言段落")
        if self.action == "merge_groups":
            if not self.group_id or not self.target_group_id or self.group_id == self.target_group_id:
                raise ValueError("合并需指定两个不同的声音组")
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
    source: Literal["microphone", "system", "file"]
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=3_600_000)


class NativeGroupSuggestion(Contract):
    profile_id: str = Field(pattern=OPAQUE_ID)
    confidence_band: Literal["high", "medium"] = "medium"


class NativeAnalyzeComplete(Contract):
    ok: bool
    segments: list[NativeAnalyzedSegment] = Field(default_factory=list, max_length=4000)
    group_suggestions: dict[str, NativeGroupSuggestion] = Field(default_factory=dict)
    error: str | None = Field(default=None, max_length=300)


class NativeLiveSegment(Contract):
    capture_epoch: str = Field(min_length=1, max_length=96)
    source: Literal["microphone", "system"]
    segment_id: str = Field(min_length=1, max_length=240)
    quality: Literal["speech", "overlap", "unresolved"]
    group: str | None = Field(default=None, pattern=GROUP_ID)
    voiced_ms: int = Field(default=0, ge=0, le=3_600_000)
    suggested_profile_id: str | None = Field(default=None, pattern=OPAQUE_ID)
    confidence_band: Literal["high", "medium"] | None = None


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
            }
        return {
            "enabled": False,
            "auto_enable_new_meetings": False,
            "live_suggestions_enabled": True,
            "version": 0,
        }

    def is_enabled(self) -> bool:
        with self.wb.store.read_transaction() as db:
            return self._settings_in(db)["enabled"]

    def get_settings(self, actor: dict) -> dict:
        with self.wb.store.read_transaction() as db:
            self._owner_member(db, actor)
            return self._settings_in(db)

    def update_settings(self, actor: dict, change: SpeakerLocalSettingsUpdate) -> dict:
        with self.wb.store.transaction() as db:
            self._owner_member(db, actor)
            cur = self._settings_in(db)
            updated = {
                "enabled": change.enabled,
                "auto_enable_new_meetings": change.auto_enable_new_meetings if change.enabled else False,
                "live_suggestions_enabled": change.live_suggestions_enabled,
                "version": cur["version"] + 1,
            }
            self.wb.store._put(db, SETTINGS_KIND, "default", updated)
            return updated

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

    def _meeting_state_in(self, db, meeting: dict, owner_id: str, settings: dict) -> dict:
        row = _get(db, MEETING_KIND, meeting["id"])
        if row and row.get("project_id") == meeting["project_id"]:
            return row
        return {
            "project_id": meeting["project_id"],
            "owner_id": owner_id,
            "meeting_id": meeting["id"],
            "enabled": False,
            "match_enabled": bool(settings.get("live_suggestions_enabled", True)),
            "version": 0,
            "analysis_job": {"state": "idle"},
            "segments": {},
            "group_labels": {},
            "segment_overrides": {},
            "group_suggestions": {},
            "rejected_suggestions": {},
            "history": [],
        }

    def _sweep_expired_samples(self, db, project_id: str):
        now = self.now()
        for sid, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("state") in {"waiting_vault", "active"} and sample.get("expires_at", 0) <= now:
                self._freeze_sample(db, sid, sample)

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
            if not updated.get("model_generation"):
                updated["model_generation"] = DEFAULT_MODEL_GENERATION
        else:
            updated["state"] = "removed"
        self.wb.store._put(db, SAMPLE_KIND, sid, updated)

    def has_pending_work(self, db, project_id: str) -> bool:
        for _, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("state") == "cleanup_pending":
                return True
        for _, mstate in _all_by_project(db, MEETING_KIND, project_id):
            job = mstate.get("analysis_job") or {}
            if job.get("state") in {"queued", "running"}:
                return True
        return False

    def delete_meeting(self, db, mid: str, project_id: str):
        """Run inside meeting deletion fence transaction."""
        db.execute(
            "DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.project_id')=?",
            (MEETING_KIND, mid, project_id),
        )
        for sid, sample in _all_by_project(db, SAMPLE_KIND, project_id):
            if sample.get("meeting_id") == mid:
                self._freeze_sample(db, sid, sample)

    # MARK: - Audio Track Resolution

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
        return tracks

    def _resolve_segment_audio(self, meeting: dict, seg: dict) -> tuple[str, int, int]:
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
        seg_epoch = seg.get("capture_epoch")
        seg_source = seg.get("source")
        chosen = None
        for rec in tracks:
            if rec.get("epoch") == seg_epoch and rec.get("source") == seg_source:
                chosen = rec
                break
        if chosen is None and meeting.get("input_kind") == "audio_file" and tracks:
            chosen = tracks[0]
        require(chosen and chosen.get("path"), "找不到该发言对应的本机已保存原音文件，请先结束本轮录音后再登记声纹", 409)
        return str(chosen["path"]), start_ms, clamped_end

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
                and sample.get("model_generation")
                and sample.get("expires_at", 0) > now
            ):
                items.append({
                    "profile_id": sample["profile_id"],
                    "sample_id": sid,
                    "physical_version": int(sample.get("physical_version", 1)),
                    "model_generation": sample["model_generation"],
                })
        return items

    def _meeting_segments(self, db, mid: str) -> list[dict]:
        prefix = mid + ":"
        rows = db.execute(
            "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?",
            (prefix, mid + ";"),
        )
        segs = []
        for (raw,) in rows:
            row = json.loads(raw)
            if (
                row.get("meeting_id") == mid
                and row.get("type") == "transcript.final"
                and not row.get("retracted")
                and not row.get("transcript_disputed")
                and row.get("segment_id")
            ):
                segs.append(row)
        segs.sort(key=lambda r: (r.get("audio_start_ms") or 0, r.get("event_seq") or 0, r.get("segment_id") or ""))
        return segs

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
            audio_path, start_ms, end_ms = self._resolve_segment_audio(meeting, seg)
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

            # Also confirm this speaker's name in the current meeting overlay if already grouped.
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            seg_info = mstate["segments"].get(req.segment_id)
            if seg_info and seg_info.get("group"):
                gid = seg_info["group"]
                mstate["enabled"] = True
                mstate["group_labels"][gid] = {
                    "display_name": profile["display_name"],
                    "confirmed": True,
                    "profile_id": pid,
                }
                mstate["group_suggestions"].pop(gid, None)
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, req.meeting_id, mstate)
            else:
                mstate["enabled"] = True
                mstate["segment_overrides"][req.segment_id] = {"display_name": profile["display_name"]}
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, req.meeting_id, mstate)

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
            if req.action == "rename":
                profile["display_name"] = req.display_name
            elif req.action == "pause":
                profile["state"] = "paused"
            elif req.action == "resume":
                profile["state"] = "active"
            elif req.action == "forget":
                profile["state"] = "forgotten"
                for sid, s in _all_by_project(db, SAMPLE_KIND, owner["project_id"]):
                    if s.get("profile_id") == pid:
                        self._freeze_sample(db, sid, s)
            profile["version"] = int(profile.get("version", 1)) + 1
            profile["updated_at"] = now
            self.wb.store._put(db, PROFILE_KIND, pid, profile)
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
            fresh = _get(db, SAMPLE_KIND, sid)
            return {"sample_id": sid, "state": fresh["state"]}

    # MARK: - Meeting Speaker View & Controls (Owner API)

    def _project_meeting_view(self, db, owner: dict, meeting: dict, settings: dict) -> dict:
        mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
        profiles_by_id = {
            pid: p for pid, p in _all_by_project(db, PROFILE_KIND, owner["project_id"])
            if p.get("owner_id") == owner["id"] and p.get("state") != "forgotten"
        }
        active_profile_ids = {pid for pid, p in profiles_by_id.items() if p.get("state") == "active"}
        tracks = self._saved_tracks(meeting)
        all_segs = self._meeting_segments(db, meeting["id"])
        has_timed_segs = any(
            isinstance(s.get("audio_start_ms"), int) and isinstance(s.get("audio_end_ms"), int)
            and 0 <= s["audio_start_ms"] < s["audio_end_ms"]
            for s in all_segs
        )

        # Build friendly sequential group numbering (声音 1, 声音 2, ...) in order of first appearance.
        group_order: list[str] = []
        group_counts: dict[str, int] = {}
        seg_view: dict[str, dict] = {}
        raw_segs = mstate.get("segments") or {}
        group_labels = mstate.get("group_labels") or {}
        seg_overrides = mstate.get("segment_overrides") or {}
        group_suggestions = mstate.get("group_suggestions") or {}
        rejected = mstate.get("rejected_suggestions") or {}

        for seg in all_segs:
            sid = seg["segment_id"]
            info = raw_segs.get(sid)
            override = seg_overrides.get(sid) or {}
            gid = override.get("manual_group") or (info.get("group") if info else None)
            if gid:
                if gid not in group_counts:
                    group_order.append(gid)
                    group_counts[gid] = 0
                group_counts[gid] += 1

        group_index = {gid: idx + 1 for idx, gid in enumerate(group_order)}

        for seg in all_segs:
            sid = seg["segment_id"]
            info = raw_segs.get(sid)
            override = seg_overrides.get(sid) or {}
            start_ms = seg.get("audio_start_ms")
            end_ms = seg.get("audio_end_ms")
            can_enroll = bool(
                tracks
                and isinstance(start_ms, int)
                and isinstance(end_ms, int)
                and end_ms - start_ms >= 2500
                and (not info or info.get("quality") != "overlap")
            )
            if not info and not override:
                continue
            quality = (info or {}).get("quality", "speech" if override else "unresolved")
            gid = override.get("manual_group") or (info or {}).get("group")
            voiced_ms = int((info or {}).get("voiced_ms", 0))
            if override.get("cleared"):
                seg_view[sid] = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid) if gid else None,
                    "state": "anonymous" if gid else "unresolved",
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
                continue
            if override.get("display_name"):
                seg_view[sid] = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid) if gid else None,
                    "state": "confirmed",
                    "display_name": override["display_name"],
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
                continue
            if quality == "overlap":
                seg_view[sid] = {
                    "quality": "overlap",
                    "group": None,
                    "group_number": None,
                    "state": "overlap",
                    "voiced_ms": voiced_ms,
                    "can_enroll": False,
                }
                continue
            if gid:
                lbl = group_labels.get(gid)
                if lbl and lbl.get("display_name"):
                    # Keep name synced if linked to a renamed non-forgotten profile.
                    prof = profiles_by_id.get(lbl.get("profile_id") or "")
                    name = prof["display_name"] if prof else lbl["display_name"]
                    seg_view[sid] = {
                        "quality": quality,
                        "group": gid,
                        "group_number": group_index.get(gid),
                        "state": "confirmed",
                        "display_name": name,
                        "profile_id": lbl.get("profile_id") if prof else None,
                        "voiced_ms": voiced_ms,
                        "can_enroll": can_enroll,
                    }
                    continue
                sugg = group_suggestions.get(gid)
                if (
                    sugg
                    and mstate.get("match_enabled", True)
                    and sugg.get("profile_id") in active_profile_ids
                    and sugg.get("profile_id") not in (rejected.get(gid) or [])
                ):
                    prof = profiles_by_id[sugg["profile_id"]]
                    seg_view[sid] = {
                        "quality": quality,
                        "group": gid,
                        "group_number": group_index.get(gid),
                        "state": "suggested",
                        "suggested_profile_id": sugg["profile_id"],
                        "suggested_name": prof["display_name"],
                        "confidence_band": sugg.get("confidence_band", "medium"),
                        "voiced_ms": voiced_ms,
                        "can_enroll": can_enroll,
                    }
                    continue
                seg_view[sid] = {
                    "quality": quality,
                    "group": gid,
                    "group_number": group_index.get(gid),
                    "state": "anonymous",
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }
            else:
                seg_view[sid] = {
                    "quality": quality,
                    "group": None,
                    "group_number": None,
                    "state": "unresolved",
                    "voiced_ms": voiced_ms,
                    "can_enroll": can_enroll,
                }

        groups_out = []
        for gid in group_order:
            idx = group_index[gid]
            lbl = group_labels.get(gid)
            sugg = group_suggestions.get(gid)
            if lbl and lbl.get("display_name"):
                prof = profiles_by_id.get(lbl.get("profile_id") or "")
                groups_out.append({
                    "group_id": gid,
                    "group_number": idx,
                    "label_display": prof["display_name"] if prof else lbl["display_name"],
                    "confirmed": True,
                    "profile_id": lbl.get("profile_id") if prof else None,
                    "segment_count": group_counts[gid],
                })
            elif (
                sugg
                and mstate.get("match_enabled", True)
                and sugg.get("profile_id") in active_profile_ids
                and sugg.get("profile_id") not in (rejected.get(gid) or [])
            ):
                prof = profiles_by_id[sugg["profile_id"]]
                groups_out.append({
                    "group_id": gid,
                    "group_number": idx,
                    "label_display": f"声音 {idx}",
                    "confirmed": False,
                    "suggested_profile_id": sugg["profile_id"],
                    "suggested_name": prof["display_name"],
                    "confidence_band": sugg.get("confidence_band", "medium"),
                    "segment_count": group_counts[gid],
                })
            else:
                groups_out.append({
                    "group_id": gid,
                    "group_number": idx,
                    "label_display": f"声音 {idx}",
                    "confirmed": False,
                    "segment_count": group_counts[gid],
                })

        return {
            "feature_enabled": settings["enabled"],
            "enabled": bool(mstate.get("enabled", False)),
            "match_enabled": bool(mstate.get("match_enabled", True)),
            "version": int(mstate.get("version", 0)),
            "can_analyze": bool(tracks and has_timed_segs),
            "analysis": mstate.get("analysis_job") or {"state": "idle"},
            "groups": groups_out,
            "segments": seg_view,
            "can_undo": bool(mstate.get("history")),
            "active_profile_count": len(active_profile_ids),
        }

    def meeting_view(self, actor: dict, mid: str) -> dict:
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            return self._project_meeting_view(db, owner, meeting, settings)

    def set_meeting_consent(self, actor: dict, mid: str, req: MeetingSpeakerConsent) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            if req.enabled:
                require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            mstate["enabled"] = req.enabled
            if req.match_enabled is not None:
                mstate["match_enabled"] = req.match_enabled
            if not req.enabled:
                mstate["analysis_job"] = {"state": "idle"}
                mstate["group_suggestions"] = {}
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

    def trigger_analysis(self, actor: dict, mid: str, req: MeetingAnalyzeRequest) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            require(settings["enabled"], "请先在「设置 → 发言人识别」开启本机发言人识别", 409)
            meeting = self._meeting(db, owner["project_id"], mid)
            tracks = self._saved_tracks(meeting)
            require(bool(tracks), "本场尚无已保存的录音文件，请等待录音结束或导入完成后再分析", 409)
            segs = self._meeting_segments(db, mid)
            timed = [
                s for s in segs
                if isinstance(s.get("audio_start_ms"), int) and isinstance(s.get("audio_end_ms"), int)
                and 0 <= s["audio_start_ms"] < s["audio_end_ms"]
            ]
            require(bool(timed), "本场尚无带时间轴的稳定转写段落", 409)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            cur_job = mstate.get("analysis_job") or {}
            require(cur_job.get("state") not in {"queued", "running"}, "本场发言人分析正在进行中，请稍候", 409)
            job_id = secrets.token_hex(16)
            mstate["enabled"] = True
            if req.match_enabled is not None:
                mstate["match_enabled"] = req.match_enabled
            mstate["analysis_job"] = {
                "job_id": job_id,
                "state": "queued",
                "updated_at": self.now(),
                "error": None,
            }
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

    def apply_label(self, actor: dict, mid: str, req: MeetingLabelAction) -> dict:
        with self.wb.store.transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)

            if req.action == "undo":
                history = mstate.get("history") or []
                require(bool(history), "没有可撤销的发言人标注操作", 409)
                prev = history.pop()
                mstate["group_labels"] = prev["group_labels"]
                mstate["segment_overrides"] = prev["segment_overrides"]
                mstate["group_suggestions"] = prev["group_suggestions"]
                mstate["rejected_suggestions"] = prev["rejected_suggestions"]
                mstate["history"] = history
                mstate["version"] = int(mstate.get("version", 0)) + 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)
                return self._project_meeting_view(db, owner, meeting, settings)

            # Save snapshot for undo before mutating
            snap = {
                "group_labels": json.loads(json.dumps(mstate.get("group_labels") or {})),
                "segment_overrides": json.loads(json.dumps(mstate.get("segment_overrides") or {})),
                "group_suggestions": json.loads(json.dumps(mstate.get("group_suggestions") or {})),
                "rejected_suggestions": json.loads(json.dumps(mstate.get("rejected_suggestions") or {})),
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
                # Clear per-segment clears inside this group so group naming applies cleanly.
                for sid, info in (mstate.get("segments") or {}).items():
                    if info.get("group") == gid and (mstate["segment_overrides"].get(sid) or {}).get("cleared"):
                        mstate["segment_overrides"].pop(sid, None)

            elif req.action == "name_segment":
                sid = req.segment_id
                ov = dict(mstate["segment_overrides"].get(sid) or {})
                ov.pop("cleared", None)
                ov["display_name"] = req.display_name
                mstate["segment_overrides"][sid] = ov

            elif req.action == "clear_group":
                gid = req.group_id
                mstate["group_labels"].pop(gid, None)

            elif req.action == "clear_segment":
                sid = req.segment_id
                ov = dict(mstate["segment_overrides"].get(sid) or {})
                ov.pop("display_name", None)
                ov["cleared"] = True
                mstate["segment_overrides"][sid] = ov

            elif req.action == "merge_groups":
                src_g = req.group_id
                dst_g = req.target_group_id
                for sid, info in (mstate.get("segments") or {}).items():
                    if info.get("group") == src_g:
                        ov = dict(mstate["segment_overrides"].get(sid) or {})
                        ov["manual_group"] = dst_g
                        mstate["segment_overrides"][sid] = ov
                for sid, ov in list(mstate["segment_overrides"].items()):
                    if ov.get("manual_group") == src_g:
                        ov["manual_group"] = dst_g
                        mstate["segment_overrides"][sid] = ov
                mstate["group_labels"].pop(src_g, None)
                mstate["group_suggestions"].pop(src_g, None)

            elif req.action == "confirm_suggestion":
                gid = req.group_id
                sugg = (mstate.get("group_suggestions") or {}).get(gid)
                require(sugg and sugg.get("profile_id"), "当前声音组没有待确认的声纹建议", 409)
                pid = sugg["profile_id"]
                prof = _get(db, PROFILE_KIND, pid)
                require(
                    prof and prof.get("project_id") == owner["project_id"] and prof.get("state") == "active",
                    "建议对应的声纹档案已停用或删除",
                    409,
                )
                mstate["group_labels"][gid] = {
                    "display_name": prof["display_name"],
                    "confirmed": True,
                    "profile_id": pid,
                }
                mstate["group_suggestions"].pop(gid, None)

            elif req.action == "reject_suggestion":
                gid = req.group_id
                sugg = (mstate.get("group_suggestions") or {}).get(gid)
                pid = req.profile_id or (sugg or {}).get("profile_id")
                if pid:
                    rej = list(mstate["rejected_suggestions"].get(gid) or [])
                    if pid not in rej:
                        rej.append(pid)
                    mstate["rejected_suggestions"][gid] = rej
                mstate["group_suggestions"].pop(gid, None)

            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return self._project_meeting_view(db, owner, meeting, settings)

    def named_export(self, actor: dict, mid: str) -> dict:
        with self.wb.store.read_transaction() as db:
            owner = self._owner_member(db, actor)
            settings = self._settings_in(db)
            meeting = self._meeting(db, owner["project_id"], mid)
            view = self._project_meeting_view(db, owner, meeting, settings)
            segs = self._meeting_segments(db, mid)
            lines = [
                f"# {meeting.get('title') or '未命名会议'}（本机实名阅读稿）",
                "",
                "> 仅包含主持人在本机手动确认的发言人称呼；未确认的声纹建议与重叠片段保持匿名。",
                "",
            ]
            seg_map = view["segments"]
            for seg in segs:
                sid = seg["segment_id"]
                info = seg_map.get(sid) or {}
                if info.get("state") == "confirmed" and info.get("display_name"):
                    speaker = info["display_name"]
                elif info.get("state") == "overlap":
                    speaker = "多人同时发言"
                elif info.get("group_number"):
                    speaker = f"声音 {info['group_number']}"
                else:
                    speaker = "未分组发言人"
                start_ms = seg.get("audio_start_ms") or 0
                mm, ss = divmod(max(0, int(start_ms) // 1000), 60)
                lines.append(f"- **[{mm:02d}:{ss:02d}] {speaker}**：{(seg.get('text') or '').strip()}")
            safe_title = "".join(c for c in (meeting.get("title") or "meeting") if c not in '/\\:*?"<>|').strip() or "meeting"
            return {
                "filename": f"{safe_title}-本机实名阅读稿.md",
                "content": "\n".join(lines) + "\n",
            }

    # MARK: - Internal Native Coordinator APIs

    def pending_jobs(self, actor: dict) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            project_id = agent["project_id"]
            self._sweep_expired_samples(db, project_id)
            removals = []
            enrollments = []
            for sid, s in _all_by_project(db, SAMPLE_KIND, project_id):
                if s.get("owner_id") != owner["id"]:
                    continue
                if s.get("state") == "cleanup_pending":
                    removals.append({
                        "sample_id": sid,
                        "profile_id": s["profile_id"],
                        "sample_version": int(s.get("version", 1)),
                        "physical_version": int(s.get("physical_version", 1)),
                        "model_generation": s.get("model_generation"),
                    })
                elif s.get("state") == "waiting_vault" and s.get("audio_path"):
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
            analyses = []
            for mid, mstate in _all_by_project(db, MEETING_KIND, project_id):
                if mstate.get("owner_id") != owner["id"]:
                    continue
                job = mstate.get("analysis_job") or {}
                if job.get("state") == "queued" and job.get("job_id"):
                    analyses.append({"job_id": job["job_id"], "meeting_id": mid})
            return {
                "project_id": project_id,
                "owner_id": owner["id"],
                "removals": removals[:20],
                "enrollments": enrollments[:10],
                "analyses": analyses[:5],
            }

    def sample_receipt(self, actor: dict, sid: str, req: NativeSampleReceipt) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            sample = _get(db, SAMPLE_KIND, sid)
            require(sample and sample.get("project_id") == agent["project_id"], UNAVAILABLE, 404)
            require(int(sample.get("version", 1)) == req.sample_version, "样本版本已变化", 409)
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
                sample["state"] = "active"
                sample["model_generation"] = req.model_generation.upper()
                if req.voiced_ms is not None:
                    sample["voiced_ms"] = req.voiced_ms
                sample["error"] = None
                sample["version"] = req.sample_version + 1
            elif req.outcome == "failed":
                require(sample.get("state") == "waiting_vault", "样本状态不符", 409)
                sample["state"] = "failed"
                sample["error"] = req.error or "声纹提取失败"
                sample["version"] = req.sample_version + 1
            self.wb.store._put(db, SAMPLE_KIND, sid, sample)
            return {"sample_id": sid, "state": sample["state"]}

    def claim_analysis(self, actor: dict, job_id: str) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            target_mid = None
            target_state = None
            for mid, mstate in _all_by_project(db, MEETING_KIND, agent["project_id"]):
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id and job.get("state") == "queued":
                    target_mid = mid
                    target_state = mstate
                    break
            require(target_mid and target_state, "找不到待分析任务", 404)
            meeting = self._meeting(db, agent["project_id"], target_mid)
            meeting_output_root = str(self.wb.writer_for(meeting).root)
            tracks = self._saved_tracks(meeting)
            segs = self._meeting_segments(db, target_mid)

            tracks_wire = []
            used_seg_ids = set()
            for rec in tracks:
                rec_segs = []
                for s in segs:
                    sid = s["segment_id"]
                    if sid in used_seg_ids:
                        continue
                    s_ms = s.get("audio_start_ms")
                    e_ms = s.get("audio_end_ms")
                    if not (isinstance(s_ms, int) and isinstance(e_ms, int) and 0 <= s_ms < e_ms):
                        continue
                    match_track = (
                        (s.get("capture_epoch") == rec.get("epoch") and s.get("source") == rec.get("source"))
                        or (meeting.get("input_kind") == "audio_file" and rec.get("source") == "file")
                    )
                    if match_track:
                        used_seg_ids.add(sid)
                        rec_segs.append({"segment_id": sid, "start_ms": s_ms, "end_ms": e_ms})
                if rec_segs:
                    tracks_wire.append({
                        "output_root": meeting_output_root,
                        "audio_path": rec["path"],
                        "source": rec.get("source") or "file",
                        "epoch": rec.get("epoch") or "import",
                        "segments": rec_segs,
                    })

            target_state["analysis_job"]["state"] = "running"
            target_state["analysis_job"]["updated_at"] = self.now()
            self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
            active_samples = self._active_samples_wire(db, agent["project_id"], owner["id"])
            return {
                "job_id": job_id,
                "meeting_id": target_mid,
                "match_enabled": bool(target_state.get("match_enabled", True)),
                "tracks": tracks_wire,
                "active_samples": active_samples,
                "rejected_by_group": target_state.get("rejected_suggestions") or {},
            }

    def complete_analysis(self, actor: dict, job_id: str, req: NativeAnalyzeComplete) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            target_mid = None
            target_state = None
            for mid, mstate in _all_by_project(db, MEETING_KIND, agent["project_id"]):
                job = mstate.get("analysis_job") or {}
                if job.get("job_id") == job_id and job.get("state") in {"queued", "running"}:
                    target_mid = mid
                    target_state = mstate
                    break
            require(target_mid and target_state, "分析任务不存在或已结束", 404)
            if not req.ok:
                target_state["analysis_job"] = {
                    "job_id": job_id,
                    "state": "failed",
                    "updated_at": self.now(),
                    "error": req.error or "本机发言人分析失败",
                }
            else:
                seg_map = {}
                for row in req.segments:
                    seg_map[row.segment_id] = {
                        "quality": row.quality,
                        "group": row.group,
                        "voiced_ms": row.voiced_ms,
                        "source": row.source,
                    }
                target_state["segments"] = seg_map
                # Preserve human-confirmed group labels if the group still exists; update suggestions.
                valid_groups = {s.get("group") for s in seg_map.values() if s.get("group")}
                suggestions = {}
                for gid, sugg in req.group_suggestions.items():
                    if gid in valid_groups and gid not in (target_state.get("group_labels") or {}):
                        suggestions[gid] = {
                            "profile_id": sugg.profile_id,
                            "confidence_band": sugg.confidence_band,
                        }
                target_state["group_suggestions"] = suggestions
                target_state["analysis_job"] = {
                    "job_id": job_id,
                    "state": "completed",
                    "updated_at": self.now(),
                    "error": None,
                }
            target_state["version"] = int(target_state.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, target_mid, target_state)
            return {"ok": True, "state": target_state["analysis_job"]["state"]}

    def live_config(self, actor: dict, mid: str) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            settings = self._settings_in(db)
            if not settings["enabled"]:
                return {"enabled": False}
            meeting = self._meeting(db, agent["project_id"], mid)
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            if not mstate.get("enabled") and settings.get("auto_enable_new_meetings") and mstate.get("version", 0) == 0:
                mstate["enabled"] = True
                mstate["match_enabled"] = bool(settings.get("live_suggestions_enabled", True))
                mstate["version"] = 1
                self.wb.store._put(db, MEETING_KIND, mid, mstate)
            if not mstate.get("enabled"):
                return {"enabled": False}
            active_samples = self._active_samples_wire(db, agent["project_id"], owner["id"])
            return {
                "enabled": True,
                "project_id": agent["project_id"],
                "owner_id": owner["id"],
                "match_enabled": bool(mstate.get("match_enabled", True)),
                "active_samples": active_samples,
            }

    def ingest_live_segment(self, actor: dict, mid: str, req: NativeLiveSegment) -> dict:
        with self.wb.store.transaction() as db:
            agent = self._agent_member(db, actor)
            owner = self._project_owner(db, agent["project_id"])
            require(owner is not None, UNAVAILABLE, 404)
            settings = self._settings_in(db)
            if not settings["enabled"]:
                return {"accepted": False}
            meeting = self._meeting(db, agent["project_id"], mid)
            epochs = meeting.get("capture_epochs") or {}
            if epochs and req.capture_epoch not in epochs:
                return {"accepted": False}
            mstate = self._meeting_state_in(db, meeting, owner["id"], settings)
            if not mstate.get("enabled"):
                return {"accepted": False}
            mstate["segments"][req.segment_id] = {
                "quality": req.quality,
                "group": req.group,
                "voiced_ms": req.voiced_ms,
                "source": req.source,
                "epoch": req.capture_epoch,
            }
            if (
                req.group
                and req.suggested_profile_id
                and mstate.get("match_enabled", True)
                and req.group not in (mstate.get("group_labels") or {})
                and req.suggested_profile_id not in ((mstate.get("rejected_suggestions") or {}).get(req.group) or [])
            ):
                mstate["group_suggestions"][req.group] = {
                    "profile_id": req.suggested_profile_id,
                    "confidence_band": req.confidence_band or "medium",
                }
            mstate["version"] = int(mstate.get("version", 0)) + 1
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
            return {"accepted": True}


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
        return reply(service.pending_jobs(native()))

    @app.post("/internal/live/v2/speaker-local/samples/<sid>/receipt")
    def speaker_local_internal_sample_receipt(sid):
        require(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid), UNAVAILABLE, 404)
        return reply(service.sample_receipt(native(), sid, body(NativeSampleReceipt)))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/claim")
    def speaker_local_internal_analyze_claim(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.claim_analysis(native(), job_id))

    @app.post("/internal/live/v2/speaker-local/analyze/<job_id>/complete")
    def speaker_local_internal_analyze_complete(job_id):
        require(len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id), UNAVAILABLE, 404)
        return reply(service.complete_analysis(native(), job_id, body(NativeAnalyzeComplete)))

    @app.get("/internal/live/v2/meetings/<mid>/speaker-local/live-config")
    def speaker_local_internal_live_config(mid):
        return reply(service.live_config(native(), mid))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-local/live-segment")
    def speaker_local_internal_live_segment(mid):
        return reply(service.ingest_live_segment(native(), mid, body(NativeLiveSegment)))

    return service
