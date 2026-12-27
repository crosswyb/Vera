"""Versioned, purpose-bound metadata only; speaker templates stay in the host.

The synthetic gate exercises the same local record/transaction contract but
cannot authorize real subjects or assert that a signed vault is available.
"""
from contextlib import ExitStack
from hashlib import sha256
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import stat
import re
import time
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.recording_archive import VERIFIED_TRACK_AAC
from live.speaker_attribution import AttributionReference, LOCAL_CLIENTS, UNAVAILABLE, _get
from live.store import (
    LiveError,
    WB_SPK_OWNER_LOOKUP,
    WB_SPK_SAMPLE_ACTIVE_WHERE,
    require,
)
from live.speaker_restore_fence import SpeakerSnapshotMismatch, require_current_speaker_state, speaker_state_current
from live.speaker_profile_details import SpeakerProfileIdentity, project_profile_details, update_profile_identity
from live.speaker_subject_binding import bind_enrollment, current_voice_binding

PROFILE = "wb_speaker_profile"
SAMPLE = "wb_speaker_profile_sample"
MATCH_SCOPE = "wb_speaker_profile_match_scope"
OPAQUE = r"^[a-f0-9]{32}$"
PROOF = r"^local-[A-Za-z0-9_-]{12,64}$"
DAY = 86400
LEASE_SECONDS = 60
MAX_SAMPLES = 15
MAX_PROFILES = 30


class ProfileConsent(Contract):
    proof_ref: str = Field(pattern=PROOF)
    purposes: list[Literal["enroll","match","match_archived"]] = Field(min_length=1, max_length=2)
    expires_at: int = Field(gt=0)
    match_meetings: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def scoped(self):
        comparing = {"match", "match_archived"} & set(self.purposes)
        if (len(set(self.purposes))!=len(self.purposes)
                or len(comparing) > 1 or bool(comparing) != bool(self.match_meetings)
                or len(set(self.match_meetings)) != len(self.match_meetings)):
            raise ValueError("matching requires distinct eligible meeting scopes")
        return self


class EnrollItem(Contract):
    selected: bool = False
    meeting_id: str = Field(min_length=1, max_length=100)
    reference: AttributionReference
    profile_id: str | None = Field(default=None, pattern=OPAQUE)
    expected_profile_version: int = Field(default=0, ge=0)
    expected_attribution_version: int | None = Field(default=None, ge=1)
    expected_authorization_version: int | None = Field(default=None, ge=1)
    environment: Literal["desk","room","remote"] = "desk"
    consent: ProfileConsent | None = None


class EnrollBatch(Contract):
    entries: list[EnrollItem] = Field(min_length=1, max_length=12)


class ProfileControl(Contract):
    expected_profile_version: int = Field(ge=1)
    action: Literal["pause","resume","forget_voice"]


class SourceWithdrawal(Contract):
    expected_sample_version: int = Field(ge=1)


class MatchPermission(Contract):
    enabled: bool = False
    expected_version: int = Field(ge=0)
    participant_basis_ref: str | None = Field(default=None, pattern=PROOF)
    expires_at: int = Field(default=0, ge=0)


class VaultClaim(Contract):
    sample_version: int = Field(ge=1)
    purpose: Literal["store","remove"]


class VaultReceipt(Contract):
    sample_version: int = Field(ge=1)
    lease: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    outcome: Literal["prepared","activated","removed","unallocated","unavailable"]
    model_generation: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$",
    )


_ALL_QUERIES = {
    "project_id": "SELECT id,data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=?",
    "profile_id": "SELECT id,data FROM records WHERE kind=? AND json_extract(data,'$.profile_id')=?",
    "meeting_id": "SELECT id,data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?",
}


def _all(db, kind, field, value):
    # field names are fixed at source; literal JSON paths enable expression index use.
    if field == "project_id" and kind == "member":
        rows = db.execute(
            "SELECT id,data FROM records WHERE kind='member' AND json_extract(data,'$.project_id')=?",
            (value,),
        )
    else:
        rows = db.execute(_ALL_QUERIES[field], (kind, value))
    return [(key, json.loads(raw)) for key, raw in rows]


def _active_samples(db, project_id, *, state=None, states=None, profile_id=None):
    sql = f"SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE} AND json_extract(data,'$.project_id')=?"
    params = [project_id]
    if state is not None:
        sql += " AND json_extract(data,'$.state')=?"
        params.append(state)
    elif states is not None:
        placeholders = ",".join("?" for _ in states)
        sql += f" AND json_extract(data,'$.state') IN ({placeholders})"
        params.extend(states)
    if profile_id is not None:
        sql += " AND json_extract(data,'$.profile_id')=?"
        params.append(profile_id)
    rows = [(key, json.loads(raw)) for key, raw in db.execute(sql, params)]
    rows.sort(key=lambda item: item[0])
    return rows


def _owner_samples(db, project_id, owner_id):
    rows = [
        (key, json.loads(raw))
        for key, raw in db.execute(
            f"SELECT id,data FROM records WHERE {WB_SPK_OWNER_LOOKUP}"
            " AND kind='wb_speaker_profile_sample'",
            (project_id, owner_id),
        )
    ]
    rows.sort(key=lambda item: item[0])
    return rows


def _hash(token):
    return sha256(token.encode()).hexdigest()


class SpeakerProfiles:
    def __init__(self, speaker, now=time.time):
        self.speaker, self.wb, self.now = speaker, speaker.wb, now

    def member(self, db, actor, role):
        found = _get(db, "member", actor["id"])
        require(self.speaker.experimental and found and found["enabled"] and found["role"] == role, UNAVAILABLE, 404)
        require_current_speaker_state(self.wb.store, db)
        project = _get(db,"project",found["project_id"])
        require(project and project.get("data_scope")=="synthetic",UNAVAILABLE,404)
        return found

    def can_review(self, actor):
        with self.wb.store.read_transaction() as db:
            try:
                self.member(db,actor,"owner")
            except LiveError:
                return False
        return True

    def _profile(self, db, member, pid):
        profile = _get(db, PROFILE, pid)
        require(profile and profile["project_id"] == member["project_id"]
                and (member["role"] == "agent" or profile["owner_id"] == member["id"]), UNAVAILABLE, 404)
        return profile

    def _source(self, db, owner, mid, ref, *, expected_attribution=None, expected_authorization=None):
        meeting, grant = self.speaker._owner_grant(db, owner, mid)
        row = self.speaker._edit_basis(db, owner, meeting, grant, [ref])[0]
        require(row["state"]=="confirmed" and (expected_attribution is None or row["attribution_version"]==expected_attribution)
                and (expected_authorization is None or grant["version"]==expected_authorization),
                "当前归属已变更，请重新核对并确认后再保留样本",409)
        item = _get(db, "wb_segment", mid + ":" + ref.segment_id)
        epoch = meeting.get("capture_epochs",{}).get(row["epoch"],{})
        matches = [r for r in meeting.get("recordings",()) if r.get("epoch")==row["epoch"]
                   and r.get("source")==row["source"] and r.get("state")=="saved"
                   and r.get("path") and r.get("closed_identity")]
        require(len(matches)==1 and epoch.get("state")=="complete" and not epoch.get("gaps"),
                "本段录音尚未封口或未完全保存",409)
        recording = matches[0]
        self._track_representation(db, meeting, recording)
        require(item and 0 <= item["audio_start_ms"] < item["audio_end_ms"] <= recording.get("duration_ms",0),
                "本段无可信样本区间",409)
        return {"meeting_id": mid, "segment_id": ref.segment_id, "revision": ref.revision,
                "scope": [row["epoch"],row["source"],row.get("manual_group") or row["group"]],
                "grant": grant["version"], "source_range": [item["audio_start_ms"], item["audio_end_ms"]],
                "recording_id": recording["id"],
                "sealed_source":_hash(json.dumps(recording["closed_identity"],separators=(",",":")))}

    def _track_representation(self, db, meeting, recording):
        """Verify the concrete single track; no paths/receipts reach owner JSON."""
        rel = Path(recording["path"])
        source, epoch = recording.get("source"), recording.get("epoch")
        require(source in {"microphone", "system"} and epoch and recording["id"] == f"{epoch}:{source}"
                and not rel.is_absolute() and ".." not in rel.parts
                and rel.parent == Path(meeting.get("directory") or "")
                and rel.name == f"01-原始音频-{source}-{epoch}{rel.suffix}",
                "本段原录音身份已变化",409)
        try:
            directory = self.wb._deletion_directory(db, meeting)
            path = self.wb.writer_for(meeting).path(str(rel))
            info = path.lstat()
            actual = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
            require(directory == path.parent and stat.S_ISREG(info.st_mode) and info.st_size > 0,
                    "本段原录音身份已变化",409)
            if rel.suffix == ".caf":
                require(actual == recording["closed_identity"], "本段原录音身份已变化",409)
                return None  # Existing isolated CAF lab contract. No AAC substitution.
            receipt = recording.get("verified_track_archive") or {}
            shape = receipt.get("representation") or {}
            rate, frames = shape.get("sample_rate"), shape.get("frames")
            require(rel.suffix == ".m4a" and recording.get("archive_state") == "saved"
                    and shape.get("kind") == VERIFIED_TRACK_AAC and shape.get("recording_id") == recording["id"]
                    and shape.get("epoch") == epoch and shape.get("source") == source
                    and receipt.get("original_identity") == recording["closed_identity"]
                    and actual == shape.get("identity")
                    and type(rate) is int and 8000 <= rate <= 96000 and shape.get("channels") == 1
                    and type(frames) is int and frames > 0 and frames == recording.get("frames_received")
                    and frames * 1000 // rate == recording.get("duration_ms"),
                    "本段 M4A 无当前分轨归档凭证",409)
            return {key: shape[key] for key in ("kind", "recording_id", "epoch", "source",
                                                "identity", "sample_rate", "channels", "frames")}
        except OSError as exc:
            raise LiveError("本段原录音身份已变化",409) from exc

    def enroll_batch(self, actor, batch):
        with self.wb.store.read_transaction() as db:
            self.member(db, actor, "owner")
        results = []
        for item in batch.entries:
            if not item.selected:
                results.append({"state":"not_selected"})
                continue
            try:
                results.append(self.enroll(actor,item))
            except LiveError as exc:
                results.append({"state": "unavailable" if exc.status == 404 else "needs_review"})
            except (OSError, sqlite3.Error):
                # Separate transaction per person. Earlier commits are never
                # reverted or reported lost by a different local write error.
                results.append({"state": "not_completed"})
        return {"results": results, "voice_matching": "not_validated"}

    def enroll(self, actor, item):
        expiry = item.consent.expires_at if item.consent else 0
        if item.consent and "match_archived" in item.consent.purposes:
            require(getattr(self.wb, "speaker_match_qa", None), "未开启独立合成会后匹配入口", 409)
        require(item.selected and item.consent and item.expected_attribution_version is not None
                and item.expected_authorization_version is not None and "enroll" in item.consent.purposes
                and self.now() < expiry <= self.now() + 365 * DAY, "需要逐人登记保留用途和有效授权", 409)
        mid = item.meeting_id
        with self.wb.store.transaction() as db:
            owner = self.member(db,actor,"owner")
            basis = self._source(db,owner,mid,item.reference,expected_attribution=item.expected_attribution_version,
                                 expected_authorization=item.expected_authorization_version)
            project = owner["project_id"]
            for target in item.consent.match_meetings:
                self.speaker._meeting(db, owner, target, "owner")
            if item.profile_id:
                pid = item.profile_id
                profile = self._profile(db, owner, pid)
                require(profile["version"] == item.expected_profile_version and profile["state"] == "available",
                        "人物档案已变化或已停止使用",409)
            else:
                require(item.expected_profile_version == 0 and len(_all(db,PROFILE,"project_id",project)) < MAX_PROFILES,
                        "新档案已超上限",409)
                pid = secrets.token_hex(16)
                profile = {"project_id":project,"owner_id":owner["id"],"version":0,"state":"available"}
            existing = _active_samples(db, project, profile_id=pid)
            live = [p for _, p in existing if p["state"] not in {"cleanup_pending", "removed"}]
            require(len(live)<MAX_SAMPLES and sum(p["environment"] == item.environment for p in live)<5,
                    "样本已达上限，请预览后另选",409)
            duplicates = _all(db,SAMPLE,"meeting_id",mid)
            require(not any(p["project_id"]==project and p["state"]!="removed"
                        and p["source"]["segment_id"] == item.reference.segment_id for _,p in duplicates),
                    "同一来源已有样本或正在清理",409)
            if item.profile_id:
                # Preserve already-approved samples. Discard only in-flight
                # authority; the host must re-attest any prepared sample.
                for old_sid, p in existing:
                    if p.pop("lease",None):
                        if p["state"] == "prepared":
                            p["state"] = "waiting_vault"
                        self.wb.store._put(db,SAMPLE,old_sid,p)
            profile["version"] += 1
            profile["inventory_version"] = profile.get("inventory_version",0) + 1
            self.wb.store._put(db,PROFILE,pid,profile)
            basis["subject_generation"] = bind_enrollment(db, self.wb, owner, mid, item.reference.segment_id, pid)
            sid = secrets.token_hex(16)
            clean_consent = {"basis_digest":_hash(project+":"+pid+":"+item.consent.proof_ref),"purposes":sorted(item.consent.purposes),
                             "expires_at":expiry,"recorded_at":int(self.now()),"match_meetings":item.consent.match_meetings}
            self.wb.store._put(db,SAMPLE,sid,{"profile_id":pid, "project_id":project, "owner_id":owner["id"],
                              "meeting_id":mid, "source":basis, "state":"waiting_vault","version":1,
                              "vault_store_issued":False,
                              "environment":item.environment, "consent":clean_consent})
            return {"state":"waiting_vault","profile_id":pid,"profile_version":profile["version"],
                    "sample_id":sid,"sample_version":1}

    def _freeze(self,db,sid,sample):
        from live.speaker_cleanup import freeze_speaker_sample

        freeze_speaker_sample(db, self.wb, sid, sample)

    def _source_current(self, db, sample):
        owner = _get(db,"member",sample["owner_id"])
        if not owner or not owner.get("enabled") or owner["role"]!="owner" or owner["project_id"]!=sample["project_id"]:
            return False
        if (sample.get("consent") or {}).get("expires_at",0)<=self.now():
            return False
        source = sample["source"]
        generation = source.get("subject_generation")
        if not generation or generation != current_voice_binding(
                db, owner, sample["meeting_id"], source["segment_id"], sample["profile_id"]):
            return False
        try:
            current = self._source(db,owner,sample["meeting_id"],
                AttributionReference(segment_id=source["segment_id"],revision=source["revision"]))
            # User display-name changes do not change the verified person scope.
            return current == {k: v for k, v in source.items() if k != "subject_generation"}
        except LiveError:
            return False

    def _verify_samples_batch(self, db, samples, *, fence_verified=False, need_review_rows=True):
        """Verify active samples grouped by meeting in one batched pass.

        Returns {sample_id: verified_review_row} (or {sample_id: True} when
        need_review_rows=False and _source_current/_source is monkeypatched).
        """
        active = [
            (sid, sample)
            for sid, sample in samples
            if sample["state"] not in {"cleanup_pending", "removed"}
        ]
        if not active:
            return {}
        if (
            "_source_current" in self.__dict__
            or type(self)._source_current is not SpeakerProfiles._source_current
            or "_source" in self.__dict__
            or type(self)._source is not SpeakerProfiles._source
            or not hasattr(self.speaker, "_review_in")
            or not hasattr(self.speaker, "_grant")
        ):
            verified_map = {}
            for sid, sample in active:
                if not self._source_current(db, sample):
                    continue
                if not need_review_rows:
                    verified_map[sid] = True
                    continue
                owner = _get(db, "member", sample["owner_id"])
                basis = sample["source"]
                ref = AttributionReference(segment_id=basis["segment_id"], revision=basis["revision"])
                try:
                    meeting, grant = self.speaker._owner_grant(db, owner, basis["meeting_id"])
                    verified = self.speaker._edit_basis(db, owner, meeting, grant, [ref])[0]
                    if verified["state"] == "confirmed":
                        verified_map[sid] = verified
                except LiveError:
                    continue
            return verified_map

        if not self.speaker.experimental:
            return {}
        if not fence_verified:
            require_current_speaker_state(self.wb.store, db)

        owners_cache = {}
        projects_cache = {}
        grouped = {}
        for sid, sample in active:
            if (sample.get("consent") or {}).get("expires_at", 0) <= self.now():
                continue
            source = sample["source"]
            if not source.get("subject_generation"):
                continue
            oid = sample["owner_id"]
            if oid not in owners_cache:
                owners_cache[oid] = _get(db, "member", oid)
            owner = owners_cache[oid]
            if (
                not owner
                or not owner.get("enabled")
                or owner["role"] != "owner"
                or owner["project_id"] != sample["project_id"]
            ):
                continue
            pid = owner["project_id"]
            if pid not in projects_cache:
                projects_cache[pid] = _get(db, "project", pid)
            project = projects_cache[pid]
            if not project or project.get("data_scope") != "synthetic":
                continue
            grouped.setdefault((oid, pid, sample["meeting_id"]), []).append((sid, sample))

        if not grouped:
            return {}

        meetings_cache = {}
        grants_cache = {}
        track_ok_cache = {}
        verified_map = {}

        for (oid, pid, mid), group in grouped.items():
            owner = owners_cache[oid]
            if mid not in meetings_cache:
                meetings_cache[mid] = _get(db, "wb_meeting", mid)
            meeting = meetings_cache[mid]
            if (
                not meeting
                or meeting["project_id"] != pid
                or meeting["state"] not in {"active", "ended"}
                or meeting.get("input_kind", "live") != "live"
                or meeting.get("data_scope") != "synthetic"
                or meeting.get("mode") == "demo"
            ):
                continue
            if mid not in grants_cache:
                grants_cache[mid] = self.speaker._grant(db, meeting)
            grant = grants_cache[mid]
            if not grant["enabled"] or grant.get("owner_id") != oid:
                continue

            seg_keys = tuple(dict.fromkeys(mid + ":" + s["source"]["segment_id"] for _, s in group))
            bindings = {}
            for i in range(0, len(seg_keys), 500):
                chunk = seg_keys[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for bid, braw in db.execute(
                    f"SELECT id,data FROM records WHERE kind='wb_speaker_subject_binding' AND id IN ({placeholders})",
                    chunk,
                ):
                    bindings[bid] = json.loads(braw)

            bound_group = []
            for sid, sample in group:
                source = sample["source"]
                brow = bindings.get(mid + ":" + source["segment_id"])
                if (
                    brow
                    and brow["owner_id"] == owner["id"]
                    and brow["project_id"] == owner["project_id"]
                    and sample["profile_id"]
                    and brow["profile_id"] == sample["profile_id"]
                    and brow["generation"] == source["subject_generation"]
                ):
                    bound_group.append((sid, sample))
            if not bound_group:
                continue

            bound_keys = tuple(dict.fromkeys(mid + ":" + s["source"]["segment_id"] for _, s in bound_group))
            segments = {}
            for i in range(0, len(bound_keys), 500):
                chunk = bound_keys[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for skey, sraw in db.execute(
                    f"SELECT id,data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                    chunk,
                ):
                    segments[skey] = json.loads(sraw)

            unique_refs = {}
            for _, sample in bound_group:
                src = sample["source"]
                ref_key = (src["segment_id"], src["revision"])
                if ref_key not in unique_refs:
                    unique_refs[ref_key] = AttributionReference(
                        segment_id=src["segment_id"], revision=src["revision"]
                    )
            review_items = self.speaker._review_in(
                db, owner, meeting, grant, list(unique_refs.values()), prefetched_segments=segments
            )["items"]
            reviewed_by_ref = {(r["segment_id"], r["revision"]): r for r in review_items}

            recordings = meeting.get("recordings", ())
            capture_epochs = meeting.get("capture_epochs", {})
            for sid, sample in bound_group:
                source = sample["source"]
                row = reviewed_by_ref.get((source["segment_id"], source["revision"]))
                if not row or row["state"] != "confirmed":
                    continue
                item = segments.get(mid + ":" + source["segment_id"])
                epoch = capture_epochs.get(row["epoch"], {})
                matches = [
                    r
                    for r in recordings
                    if r.get("epoch") == row["epoch"]
                    and r.get("source") == row["source"]
                    and r.get("state") == "saved"
                    and r.get("path")
                    and r.get("closed_identity")
                ]
                if len(matches) != 1 or epoch.get("state") != "complete" or epoch.get("gaps"):
                    continue
                recording = matches[0]
                tkey = (mid, recording["id"])
                if tkey not in track_ok_cache:
                    try:
                        self._track_representation(db, meeting, recording)
                        track_ok_cache[tkey] = True
                    except LiveError:
                        track_ok_cache[tkey] = False
                if not track_ok_cache[tkey]:
                    continue
                if not (
                    item
                    and 0 <= item["audio_start_ms"] < item["audio_end_ms"] <= recording.get("duration_ms", 0)
                ):
                    continue
                current = {
                    "meeting_id": mid,
                    "segment_id": source["segment_id"],
                    "revision": source["revision"],
                    "scope": [row["epoch"], row["source"], row.get("manual_group") or row["group"]],
                    "grant": grant["version"],
                    "source_range": [item["audio_start_ms"], item["audio_end_ms"]],
                    "recording_id": recording["id"],
                    "sealed_source": _hash(json.dumps(recording["closed_identity"], separators=(",", ":"))),
                }
                if current == {k: v for k, v in source.items() if k != "subject_generation"}:
                    verified_map[sid] = row

        return verified_map

    def sweep(self, mid=None, *, project=None, owner_id=None):
        with self.wb.store.transaction() as db:
            if not speaker_state_current(self.wb.store, db):
                return
            if mid is not None:
                samples = _all(db, SAMPLE, "meeting_id", mid)
            elif project is not None:
                samples = _active_samples(db, project, states=("waiting_vault", "prepared", "active"))
            else:
                samples = [
                    (key, json.loads(raw))
                    for key, raw in db.execute(
                        f"SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}"
                        " AND json_extract(data,'$.state') IN ('waiting_vault','prepared','active')"
                    )
                ]
            candidates = [
                (sid, sample)
                for sid, sample in samples
                if (project is None or sample["project_id"] == project)
                and (owner_id is None or sample["owner_id"] == owner_id)
                and sample["state"] not in {"cleanup_pending", "removed"}
            ]
            verified = self._verify_samples_batch(
                db, candidates, fence_verified=True, need_review_rows=False
            )
            for sid, sample in candidates:
                if sid not in verified:
                    self._freeze(db, sid, sample)

    def invalidate_meeting(self, db, mid, project):
        for sid, sample in _all(db, SAMPLE, "meeting_id", mid):
            if sample["project_id"] == project:
                self._freeze(db, sid, sample)
        scope = _get(db, MATCH_SCOPE, mid)
        if scope and scope["project_id"] == project:
            # Retain the version across off/on: a late form from an old scope
            # must not see a fresh version zero after the user revokes it.
            scope.update(version=scope["version"] + 1, enabled=False, expires_at=0, basis_digest=None)
            self.wb.store._put(db, MATCH_SCOPE, mid, scope)

    def delete_meeting(self, db, mid, project):
        for sid,sample in _all(db,SAMPLE,"meeting_id",mid):
            if sample["project_id"]==project:
                self._freeze(db,sid,sample)
        db.execute("DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.project_id')=?",
                   (MATCH_SCOPE,mid,project))

    def control(self, actor, pid, change):
        with self.wb.store.transaction() as db:
            owner = self.member(db,actor,"owner")
            profile = self._profile(db,owner,pid)
            require(profile["version"]==change.expected_profile_version and profile["state"]!="forgotten",
                    "人物档案版本已变化",409)
            intended = {"pause":"paused","resume":"available","forget_voice":"forgotten"}[change.action]
            samples = _active_samples(db, owner["project_id"], profile_id=pid)
            for sid,sample in samples:
                if change.action=="forget_voice" or not self._source_current(db,sample):
                    self._freeze(db,sid,sample)
                elif sample.get("lease"):
                    sample.pop("lease")
                    self.wb.store._put(db,SAMPLE,sid,sample)
            profile = self._profile(db,owner,pid)
            profile.update(state=intended,version=profile["version"]+1,
                           inventory_version=profile.get("inventory_version",0)+1)
            self.wb.store._put(db,PROFILE,pid,profile)
            return self._summary(db,pid,profile)

    def _summary(self, db, pid, profile, *, owner=None, details=False, samples=None,
                 verified_samples=None, fence_verified=False):
        counts = {name: 0 for name in ("waiting_vault", "prepared", "active", "cleanup_pending", "removed")}
        if samples is None:
            samples = [
                (sid, sample)
                for sid, sample in _owner_samples(db, profile["project_id"], profile["owner_id"])
                if sample.get("profile_id") == pid
            ]
        else:
            samples = [
                (sid, sample)
                for sid, sample in samples
                if sample["project_id"] == profile["project_id"] and sample["owner_id"] == profile["owner_id"]
            ]
        for _, sample in samples:
            counts[sample["state"]] += 1
        owner = owner or _get(db, "member", profile["owner_id"])
        if fence_verified and verified_samples is None:
            verified_samples = self._verify_samples_batch(db, samples, fence_verified=True)
        projection = project_profile_details(
            self, db, owner, profile, samples, verified_samples=verified_samples
        )
        if not details:
            projection = {k: v for k, v in projection.items() if k not in ("identity", "sources", "sources_partial")}
        return {"profile_id": pid, "version": profile["version"], "state": profile["state"], "samples": counts,
                "matching_available": False, **projection}

    def _read_profiles(self, actor, project):
        store = self.wb.store
        for attempt in range(4):
            # A withdrawal publishes its independent record just before COMMIT.
            # On mismatch, discard the snapshot and wait for the writer. Pin
            # and validate a new read before releasing the write slot.
            with ExitStack() as barrier:
                if attempt:
                    barrier.enter_context(store.transaction())
                with store.read_transaction() as db:
                    try:
                        owner = self.member(db, actor, "owner")
                    except SpeakerSnapshotMismatch:
                        if attempt:  # A mismatch under BEGIN IMMEDIATE is conclusive.
                            raise
                        continue
                    barrier.close()
                    result = project(db, owner)
                    try:
                        require_current_speaker_state(store, db)
                    except SpeakerSnapshotMismatch:
                        # Another withdrawal completed while scanning the samples.
                        if attempt == 3:
                            raise
                        continue
                    return owner, result

    def list_profiles(self, actor):
        def load(db, owner):
            rows = _all(db, PROFILE, "project_id", owner["project_id"])
            all_samples = _owner_samples(db, owner["project_id"], owner["id"])
            active_samples = [
                (sid, sample)
                for sid, sample in all_samples
                if sample["state"] not in {"cleanup_pending", "removed"}
            ]
            verified_map = self._verify_samples_batch(db, active_samples, fence_verified=True)
            if attempt == 0 and any(sid not in verified_map for sid, _ in active_samples):
                return None
            by_profile = {}
            for sid, sample in all_samples:
                # Unbound tombstones did not match the former per-profile lookup.
                if isinstance(profile_id := sample.get("profile_id"), str):
                    by_profile.setdefault(profile_id, []).append((sid, sample))
            return {
                "profiles": [
                    self._summary(
                        db,
                        key,
                        profile,
                        owner=owner,
                        samples=by_profile.get(key, ()),
                        verified_samples=verified_map,
                    )
                    for key, profile in rows
                    if profile["owner_id"] == owner["id"]
                ],
                "voice_matching": "not_validated",
            }

        for attempt in range(2):
            owner, result = self._read_profiles(actor, load)
            if result is not None:
                return result
            self.sweep(project=owner["project_id"], owner_id=owner["id"])

    def details(self, actor, pid):
        def load(db, owner):
            profile = self._profile(db, owner, pid)
            return self._summary(db, pid, profile, owner=owner, details=True, fence_verified=True)

        _, result = self._read_profiles(actor, load)
        return result

    def update_identity(self, actor, pid, change):
        with self.wb.store.transaction() as db:
            owner = self.member(db, actor, "owner")
            profile = self._profile(db, owner, pid)
            update_profile_identity(self.wb.store, db, PROFILE, pid, profile, change)
            return self._summary(db, pid, profile, owner=owner, details=True)

    def remove_source(self,actor,sid,change):
        with self.wb.store.transaction() as db:
            owner = self.member(db,actor,"owner")
            sample = _get(db,SAMPLE,sid)
            require(sample and sample["owner_id"]==owner["id"] and sample["project_id"]==owner["project_id"],
                    UNAVAILABLE,404)
            require(sample["version"]==change.expected_sample_version,"样本状态已变更",409)
            self._freeze(db,sid,sample)
            current = _get(db, SAMPLE, sid)
            return {"sample_id":sid,"sample_version":current["version"],"state":current["state"]}

    def meeting_permission_status(self,actor,mid):
        with self.wb.store.read_transaction() as db:
            owner=self.member(db,actor,"owner")
            meeting=self.speaker._meeting(db,owner,mid,"owner")
            speaker_grant=self.speaker._grant(db,meeting)
            current=_get(db,MATCH_SCOPE,mid) or {"version":0,"owner_id":owner["id"]}
            require(current["owner_id"]==owner["id"],UNAVAILABLE,404)
            scope = "off"
            if (current.get("enabled") and speaker_grant.get("enabled")
                    and current["speaker_grant"]==speaker_grant["version"]):
                scope = "recorded" if current["expires_at"] > self.now() else "expired"
            return {"version":current["version"],"scope":scope,"available":False,
                    "may_enable":bool(meeting["state"]=="active" and speaker_grant.get("enabled"))}

    def meeting_permission(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            owner = self.member(db,actor,"owner")
            meeting, speaker_grant = self.speaker._owner_grant(db,owner,mid)
            require(meeting["state"]=="active","归档会话不能开启本场匹配",409)
            current = _get(db,MATCH_SCOPE,mid) or {"version":0,"owner_id":owner["id"]}
            require(current["version"]==change.expected_version and current["owner_id"]==owner["id"],
                    "本场许可已变更",409)
            require(not change.enabled or (change.participant_basis_ref and
                    self.now()<change.expires_at<=self.now()+6*3600), "需独立确认全体可能参与比对的人员及有效期",409)
            state = {"version":current["version"]+1,"enabled":change.enabled,"owner_id":owner["id"],
                     "project_id":meeting["project_id"],"speaker_grant":speaker_grant["version"],
                     "expires_at":change.expires_at if change.enabled else 0,
                     "basis_digest":_hash(change.participant_basis_ref) if change.enabled else None}
            self.wb.store._put(db,MATCH_SCOPE,mid,state)
            # An owner can stage consent, but this never activates matching.
            return {"version":state["version"],"scope":"recorded" if change.enabled else "off","available":False}

    def _host(self,db,actor,sid):
        agent = self.member(db,actor,"agent")
        sample = _get(db,SAMPLE,sid)
        require(sample and sample["project_id"]==agent["project_id"],UNAVAILABLE,404)
        return agent,sample,self._profile(db,agent,sample["profile_id"])

    def _refresh_host_source(self,actor,sid):
        with self.wb.store.read_transaction() as db:
            _,sample,_ = self._host(db,actor,sid)
        self.sweep(mid=sample["meeting_id"],project=sample["project_id"],owner_id=sample["owner_id"])

    def pending(self, actor):
        """Only the explicitly enabled synthetic native host sees active jobs."""
        with self.wb.store.read_transaction() as db:
            agent = self.member(db, actor, "agent")
            owners = [row for _, row in _all(db, "member", "project_id", agent["project_id"])
                      if row.get("role") == "owner" and row.get("enabled")]
            require(len(owners) == 1, UNAVAILABLE, 404)
            owner = owners[0]
        self.sweep(project=agent["project_id"], owner_id=owner["id"])
        with self.wb.store.read_transaction() as db:
            self.member(db, actor, "agent")
            candidates = []
            cursor = ""
            while len(candidates) < 20:
                rows = db.execute(
                    f"""SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}
                    AND json_extract(data,'$.project_id')=?
                    AND json_extract(data,'$.state') IN ('cleanup_pending','waiting_vault','prepared')
                    AND json_extract(data,'$.owner_id')=? AND +id>?
                    ORDER BY +id LIMIT 48""",
                    (agent["project_id"], owner["id"], cursor),
                ).fetchall()
                if not rows:
                    break
                cursor = rows[-1][0]
                for sid, raw in rows:
                    sample = json.loads(raw)
                    if len(candidates) == 20:
                        break
                    lease = sample.get("lease") or {}
                    if lease.get("boot") == self.wb.boot_id and lease.get("until", 0) > self.now():
                        continue
                    item = {"sample_id": sid, "profile_id": sample["profile_id"],
                            "sample_version": sample["version"]}
                    if sample["state"] == "cleanup_pending":
                        physical = sample.get("vault_physical_version")
                        if sample.get("vault_store_issued") is True and isinstance(physical, int):
                            entry = {**item, "purpose": "remove", "physical_version": physical}
                            if isinstance(gen := sample.get("vault_model_generation"), str):
                                entry["model_generation"] = gen
                            candidates.append(entry)
                        continue
                    profile = self._profile(db, owner, sample["profile_id"])
                    if profile["state"] != "available" or not self._source_current(db, sample):
                        continue
                    source = sample["source"]
                    begin, end = source["source_range"]
                    if not (3000 <= end - begin <= 8000 or end - begin == 10000):
                        continue
                    meeting = _get(db, "wb_meeting", sample["meeting_id"])
                    recording = next((r for r in meeting.get("recordings", ()) if r["id"] == source["recording_id"]), None)
                    try:
                        if recording and self._track_representation(db, meeting, recording):
                            candidates.append({**item, "purpose": "store", "physical_version": sample["version"]})
                    except LiveError:
                        continue
                if len(rows) < 48:
                    break
            return {"project_id": agent["project_id"], "owner_id": owner["id"], "items": candidates}

    def claim(self, actor, sid, claim):
        self._refresh_host_source(actor,sid)
        with self.wb.store.transaction() as db:
            agent,sample,profile = self._host(db,actor,sid)
            require(sample["version"]==claim.sample_version,"样本版本已变更",409)
            if claim.purpose=="store":
                require(sample["state"] in {"waiting_vault","prepared"} and profile["state"]=="available"
                        and self._source_current(db,sample),"样本来源或授权当前不可用",409)
                # A prepared sample from another launch must be prepared again.
                sample.update(state="waiting_vault", vault_store_issued=True, vault_physical_version=sample["version"])
            else:
                require(sample["state"]=="cleanup_pending","样本不处于清理状态",409)
            lease=secrets.token_urlsafe(32)
            sample["lease"]={"digest":_hash(lease),"boot":self.wb.boot_id,"agent_id":agent["id"],
                             "until":self.now()+LEASE_SECONDS,"purpose":claim.purpose,"profile_version":profile["version"],
                             "inventory_version":profile.get("inventory_version",0)}
            self.wb.store._put(db,SAMPLE,sid,sample)
            result={"sample_id":sid,"profile_id":sample["profile_id"],"sample_version":sample["version"],
                    "purpose":claim.purpose,"lease":lease}
            if isinstance(physical := sample.get("vault_physical_version"), int):
                result["physical_version"] = physical
            if claim.purpose == "remove" and isinstance(gen := sample.get("vault_model_generation"), str):
                result["model_generation"] = gen
            if claim.purpose=="store":
                source = {k: v for k, v in sample["source"].items() if k != "subject_generation"}
                meeting = _get(db, "wb_meeting", sample["meeting_id"])
                track = next((r for r in meeting.get("recordings", ()) if r["id"] == source["recording_id"]), None)
                require(track, "本段原录音不存在",409)
                if representation := self._track_representation(db, meeting, track):
                    source.update(representation=representation, archive_directory=meeting["directory"])
                # No path, raw original identity or kernel locator is ever
                # inherited from the renderer's preview or request body.
                result["source"] = source
            return result

    def receive(self, actor, sid, receipt):
        self._refresh_host_source(actor,sid)
        with self.wb.store.transaction() as db:
            agent,sample,profile = self._host(db,actor,sid)
            lease=sample.get("lease") or {}
            purpose=lease.get("purpose")
            require(sample["version"]==receipt.sample_version and lease.get("boot")==self.wb.boot_id
                    and lease.get("agent_id")==agent["id"] and lease.get("until",0)>self.now()
                    and lease.get("profile_version")==profile["version"]
                    and lease.get("inventory_version")==profile.get("inventory_version",0)
                    and hmac.compare_digest(lease.get("digest",""),_hash(receipt.lease)),
                    "样本任务已失效",409)
            if purpose=="remove":
                require(receipt.outcome in {"removed","unallocated","unavailable"} and sample["state"]=="cleanup_pending",
                        "清理回执与任务不符",409)
                if receipt.outcome=="unallocated":
                    require(sample.get("vault_store_issued") is True and
                            isinstance(sample.get("vault_physical_version"), int),
                            "无法核对未分配的存储版本",409)
                if receipt.outcome in {"removed","unallocated"}:
                    # Minimal tombstone. No retained sample, source text, or
                    # consent reference after actual isolated vault confirmation.
                    sample={name:sample[name] for name in ("profile_id","project_id","owner_id","meeting_id","version")}
                    sample.update(state="removed", physical_cleanup=(
                        "unallocated" if receipt.outcome=="unallocated" else "verified_removed"))
            else:
                require(self._source_current(db,sample) and profile["state"]=="available"
                        and receipt.outcome in {"prepared","activated","unavailable"}, "样本用途或权限已变化",409)
                if receipt.outcome=="prepared":
                    require(sample["state"]=="waiting_vault","样本保留阶段不符",409)
                    sample["state"]="prepared"
                    if receipt.model_generation:
                        sample["vault_model_generation"] = receipt.model_generation.upper()
                elif receipt.outcome=="activated":
                    require(sample["state"]=="prepared","样本确认启用之前未登记准备",409)
                    sample["state"]="active"
                    if receipt.model_generation:
                        sample["vault_model_generation"] = receipt.model_generation.upper()
                    profile["inventory_version"] = profile.get("inventory_version",0)+1
                    self.wb.store._put(db,PROFILE,sample["profile_id"],profile)
            if receipt.outcome!="prepared":
                sample.pop("lease",None)
            self.wb.store._put(db,SAMPLE,sid,sample)
            return {"state":sample["state"],"sample_version":sample["version"]}

    def eligible_inventory(self, db, actor, mid):
        """Future host-only intersection; no UI, names, bytes or actual matching."""
        agent = self.member(db,actor,"agent")
        meeting = self.speaker._meeting(db,agent,mid,"agent")
        match = _get(db,MATCH_SCOPE,mid) or {}
        if (not match.get("enabled") or match.get("project_id")!=agent["project_id"]
                or match.get("expires_at",0)<=self.now() or meeting["state"]!="active"):
            return []
        owner = _get(db,"member",match["owner_id"])
        try:
            _, grant = self.speaker._owner_grant(db,owner or {},mid)
        except (KeyError,LiveError):
            return []
        if grant["version"]!=match["speaker_grant"]:
            return []
        result = []
        samples_by_profile = {}
        for sid, sample in _active_samples(db, agent["project_id"], state="active"):
            samples_by_profile.setdefault(sample["profile_id"], []).append((sid, sample))
        for pid, profile in _all(db, PROFILE, "project_id", agent["project_id"]):
            if profile["state"] != "available" or profile["owner_id"] != owner["id"]:
                continue
            for sid, sample in samples_by_profile.get(pid, ()):
                if ("match" in sample["consent"]["purposes"]
                        and mid in sample["consent"]["match_meetings"] and self._source_current(db, sample)):
                    result.append({"profile_id": pid, "inventory_version": profile["inventory_version"],
                                   "sample_id": sid, "sample_version": sample["version"]})
        return result


def register_speaker_profiles(app, speaker, body, native_token):
    # Registered exclusively under the separately verified synthetic workbench.
    profiles = speaker.wb.speaker_profiles = SpeakerProfiles(speaker)

    def local(role):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"]==role,UNAVAILABLE,404)

    def host():
        local("agent")
        supplied = request.headers.get("X-Vera-Speaker-Vault-Token","")
        require(native_token and hmac.compare_digest(supplied.encode(),native_token.encode()),UNAVAILABLE,404)

    @app.get("/live/v2/speaker-profiles")
    def speaker_profiles_list():
        local("owner")
        return jsonify(profiles.list_profiles(g.member))

    @app.post("/live/v2/speaker-profiles/enroll")
    def speaker_profiles_enroll():
        local("owner")
        return jsonify(profiles.enroll_batch(g.member,body(EnrollBatch)))

    @app.get("/live/v2/speaker-profiles/<pid>/details")
    def speaker_profile_details(pid):
        local("owner")
        require(re.fullmatch(OPAQUE, pid), UNAVAILABLE, 404)
        return jsonify(profiles.details(g.member, pid)), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/speaker-profiles/<pid>/identity")
    def speaker_profile_identity(pid):
        local("owner")
        require(re.fullmatch(OPAQUE, pid), UNAVAILABLE, 404)
        return jsonify(profiles.update_identity(g.member, pid, body(SpeakerProfileIdentity))), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/speaker-profiles/<pid>/control")
    def speaker_profile_control(pid):
        local("owner")
        return jsonify(profiles.control(g.member,pid,body(ProfileControl)))

    @app.post("/live/v2/speaker-profiles/samples/<sid>/remove")
    def speaker_profile_source_remove(sid):
        local("owner")
        return jsonify(profiles.remove_source(g.member,sid,body(SourceWithdrawal)))

    @app.get("/live/v2/meetings/<mid>/speaker-attribution/profile-use")
    def speaker_profile_use_status(mid):
        local("owner")
        return jsonify(profiles.meeting_permission_status(g.member,mid))

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/profile-use")
    def speaker_profile_use(mid):
        local("owner")
        return jsonify(profiles.meeting_permission(g.member,mid,body(MatchPermission)))

    @app.get("/internal/live/v2/speaker-profiles/pending")
    def speaker_vault_pending():
        host()
        return jsonify(profiles.pending(g.member)), 200, {"Cache-Control": "no-store"}

    @app.post("/internal/live/v2/speaker-profiles/samples/<sid>/claim")
    def speaker_vault_claim(sid):
        host()
        return jsonify(profiles.claim(g.member,sid,body(VaultClaim)))

    @app.post("/internal/live/v2/speaker-profiles/samples/<sid>/receipt")
    def speaker_vault_receipt(sid):
        host()
        return jsonify(profiles.receive(g.member,sid,body(VaultReceipt)))

    return profiles
