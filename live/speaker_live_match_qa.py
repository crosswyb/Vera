"""Synthetic-only active-workbench matching. No audio, templates or scores over HTTP."""
import hmac
import json
import secrets
import time
from hashlib import sha256
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.speaker_attribution import (
    AttributionReference, LOCAL_CLIENTS, NativeAttributionScope, SPEAKER_SESSION, UNAVAILABLE, _get,
)
from live.speaker_profiles import OPAQUE, PROFILE, SAMPLE, _all
from live.store import LiveError, require

SCOPE = "wb_speaker_live_match_scope"
JOB = "wb_speaker_live_match_job"
REJECTION = "wb_speaker_live_match_rejection"
LIVE_SECONDS = 16
FRAME_RATE = 16_000
FRAMES_PER_MS = 16
MAX_LOOKAHEAD = 30 * FRAME_RATE


def _digest(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(text.encode()).hexdigest()


class LivePermission(Contract):
    expected_version: int = Field(ge=0)
    mode: Literal["off", "live_match"]
    source: Literal["microphone"] | None = None
    confirmed_live: bool = False
    expires_at: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def purpose(self):
        if self.mode == "live_match":
            if not (self.confirmed_live and self.source and self.expires_at):
                raise ValueError("live matching requires a separate explicit future microphone consent")
        elif self.source or self.confirmed_live or self.expires_at:
            raise ValueError("withdrawal cannot contain authority")
        return self


class LiveClaim(NativeAttributionScope):
    first_frame: int = Field(ge=0, lt=FRAME_RATE*6*3600)
    frame_count: Literal[64000]
    sample_rate: Literal[16000]


class LiveLease(Contract):
    task_id: str = Field(pattern=OPAQUE)
    lease: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class LiveComplete(LiveLease):
    state: Literal["suggested", "unknown"]
    profile_id: str | None = Field(default=None, pattern=OPAQUE)
    reference: AttributionReference | None = None
    first_frame: int = Field(ge=0)
    last_frame: int = Field(gt=0)

    @model_validator(mode="after")
    def suggestion(self):
        if bool(self.profile_id) != (self.state == "suggested") or bool(self.reference) != (self.state == "suggested"):
            raise ValueError("only a suggested result can contain an opaque candidate and exact live reference")
        return self


class LiveDecision(Contract):
    task_id: str = Field(pattern=OPAQUE)
    decision_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["confirm", "reject"]


def remove_live_match_qa(db, mid, project):
    db.execute("""DELETE FROM records WHERE kind IN (?,?) AND id=?
              AND json_extract(data,'$.project_id')=?""", (SCOPE, JOB, mid, project))
    db.execute("""DELETE FROM records WHERE kind=? AND id>=? AND id<?
              AND json_extract(data,'$.project_id')=?""", (REJECTION, mid+":", mid+";", project))


class SpeakerLiveMatchQA:
    def __init__(self, profiles, now=time.time):
        self.profiles = profiles
        self.speaker = profiles.speaker
        self.wb = profiles.wb
        self.now = now

    def can_create(self, actor):
        return self.profiles.can_review(actor)

    def can_review(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            try:
                return self.speaker._meeting(db, actor, mid, "owner")["state"] == "active"
            except LiveError:
                return False

    def can_enroll(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            try:
                meeting, _ = self.speaker._owner_grant(db, actor, mid)
                return meeting["state"] == "ended"
            except LiveError:
                return False

    def targets(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            original, _ = self.speaker._owner_grant(db, owner, mid)
            require(original["state"] == "ended", UNAVAILABLE, 404)
            found = []
            for target, scope in _all(db, SCOPE, "project_id", original["project_id"]):
                if (target == mid or scope["owner_id"] != owner["id"] or scope["mode"] != "live_match"
                        or scope["boot"] != self.wb.boot_id or scope["expires_at"] <= self.now()):
                    continue
                try:
                    meeting, speaker = self.speaker._owner_grant(db, owner, target)
                except LiveError:
                    continue
                if meeting["state"] == "active" and speaker["version"] == scope["speech_version"]:
                    found.append({"meeting_id": target, "title": meeting["title"]})
                if len(found) >= 20:
                    break
            return {"targets": found}

    def permission(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            meeting = self.speaker._meeting(db, owner, mid, "owner")
            old = _get(db, SCOPE, mid)
            require(not old or old["owner_id"] == owner["id"], UNAVAILABLE, 404)
            version = old["version"] if old else 0
            require(value.expected_version == version, "本场实时比对许可已更新", 409)
            if value.mode == "live_match":
                _, speech = self.speaker._owner_grant(db, owner, mid)
                now = self.now()
                require(meeting["state"] == "active" and now < value.expires_at <= now + 600 and
                        not any(epoch["state"] == "recording" for epoch in meeting.get("capture_epochs", {}).values()),
                        "仅可在本轮录音前批准未来片段", 409)
            else:
                speech = {"version": 0}
            scope = {"mode": value.mode, "purpose": "future_live_capture",
                     "owner_id": owner["id"], "project_id": meeting["project_id"],
                     "version": version + 1, "speech_version": speech["version"], "source": value.source,
                     "expires_at": value.expires_at, "activated_at": self.now(), "boot": self.wb.boot_id,
                     "capture_epoch": None, "stream_id": None}
            self.wb.store._put(db, SCOPE, mid, scope)
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (JOB, mid))
            return {"state": value.mode, "use_version": scope["version"], "expires_at": value.expires_at}

    def permission_status(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            meeting = self.speaker._meeting(db, owner, mid, "owner")
            scope = _get(db, SCOPE, mid)
            require(not scope or scope["owner_id"] == owner["id"], UNAVAILABLE, 404)
            speech = self.speaker._grant(db, meeting)
            may_enable = (meeting["state"] == "active" and speech.get("enabled") and
                          speech.get("owner_id") == owner["id"] and
                          not any(e["state"] == "recording" for e in meeting.get("capture_epochs", {}).values()))
            active = bool(scope and scope["mode"] == "live_match" and speech.get("enabled") and
                          speech["version"] == scope["speech_version"] and scope["boot"] == self.wb.boot_id and
                          scope["expires_at"] > self.now() and meeting["state"] == "active")
            return {"state": "live_match" if active else "off", "use_version": scope["version"] if scope else 0,
                    "expires_at": scope["expires_at"] if active else 0, "may_enable": bool(may_enable)}

    def _active_scope(self, db, agent, mid, contract, *, use_version=None):
        meeting = self.speaker._meeting(db, agent, mid, "agent")
        epoch = self.speaker._capture(meeting, contract)
        speech = self.speaker._live_grant(db, meeting, contract)
        scope = _get(db, SCOPE, mid)
        owner = _get(db, "member", speech["owner_id"])
        require(scope and scope["mode"] == "live_match" and scope.get("purpose") == "future_live_capture", UNAVAILABLE, 404)
        require(scope["owner_id"] == speech["owner_id"] and scope["project_id"] == meeting["project_id"]
                and scope["speech_version"] == speech["version"] and scope["boot"] == self.wb.boot_id
                and (use_version is None or scope["version"] == use_version)
                and scope["source"] == contract.source and scope["source"] == "microphone"
                and scope["expires_at"] > self.now() and epoch.get("started_at", 0) >= scope["activated_at"]
                and scope["capture_epoch"] in {None, contract.capture_epoch}
                and scope["stream_id"] in {None, contract.stream_id}, UNAVAILABLE, 404)
        if scope["capture_epoch"] is None:
            # An unused consent is still for the *next* eligible round. If its
            # recording stopped before the native host claimed anything, do not
            # silently carry that consent forward to the replacement epoch.
            rounds = sorted((info["started_at"], epoch_id)
                            for epoch_id, info in meeting.get("capture_epochs", {}).items()
                            if info.get("started_at", 0) >= scope["activated_at"]
                            and contract.source in info.get("sources", ()))
            require(rounds and rounds[0][1] == contract.capture_epoch and
                    (len(rounds) == 1 or rounds[0][0] != rounds[1][0]),
                    "新一轮录音须单独确认实时比对用途", 409)
        session = _get(db, SPEAKER_SESSION, self.speaker._session_key(mid, contract))
        require(session and session["boot"] == self.wb.boot_id and session["agent_id"] == agent["id"]
                and session["project_id"] == meeting["project_id"] and session["stream_id"] == contract.stream_id
                and session["authorization_version"] == speech["version"] and session["valid_until"] > self.now(),
                UNAVAILABLE, 404)
        return owner, meeting, speech, scope, session

    def _gallery(self, db, owner, mid):
        rows, source_spans = [], {}
        # "match_archived" cannot lift this gate. Only explicit A-to-B "match"
        # sources, matching the local room mono pilot, enter the exact cohort.
        for pid, profile in _all(db, PROFILE, "project_id", owner["project_id"]):
            if profile["owner_id"] != owner["id"] or profile["state"] != "available":
                continue
            count = 0
            for sid, sample in _all(db, SAMPLE, "profile_id", pid):
                if (sample["state"] != "active" or "match" not in sample["consent"]["purposes"]
                        or mid not in sample["consent"]["match_meetings"] or not self.profiles._source_current(db, sample)):
                    continue
                source = sample["source"]
                start, end = source["source_range"]
                if (sample["meeting_id"] == mid or sample["environment"] != "room" or
                        source["scope"][1] != "microphone" or not 3000 <= end-start <= 8000 or
                        sample.get("vault_physical_version") != sample["version"]):
                    # Do not omit an independently enrolled competitor because
                    # it was incompatible. This fixture must abstain instead.
                    return []
                anchor = (pid, sample["meeting_id"], source["recording_id"])
                opened = source_spans.setdefault(anchor, [])
                if any(start < hi and lo < end for lo, hi in opened):
                    return []
                opened.append((start, end))
                original = _get(db, "wb_meeting", sample["meeting_id"])
                track = next((r for r in original.get("recordings", ()) if r["id"] == source["recording_id"]), None)
                if not track or not self.profiles._track_representation(db, original, track):
                    return []
                count += 1
                if count > 5 or len(rows) >= 40:
                    return []
                rows.append({"profile_id": pid, "sample_id": sid, "sample_version": sample["version"],
                             "expires_at": sample["consent"]["expires_at"], "repeated": True,
                             "grant_version": source["grant"], "_source_generation": source["subject_generation"],
                             "_inventory": profile["inventory_version"]})
        if len({row["profile_id"] for row in rows}) > 8:
            return []
        return sorted(rows, key=lambda row:(row["profile_id"], row["sample_id"]))

    def _watermark(self, db, mid, scope, session):
        row = db.execute("""SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
            WHERE kind='wb_segment'
              AND json_extract(data,'$.meeting_id')=?
              AND json_extract(data,'$.capture_epoch')=?
              AND json_extract(data,'$.stream_id')=?
              AND json_extract(data,'$.audio_end_ms') IS NOT NULL""",
            (mid, scope.capture_epoch, scope.stream_id)).fetchone()
        through = row[0] if row and type(row[0]) is int else 0
        return max(through, session["through_ms"]) * FRAMES_PER_MS

    def _expires(self, scope, session, inventory, now):
        return min([scope["expires_at"], session["valid_until"], now+LIVE_SECONDS,
                    *(entry["expires_at"] for entry in inventory)])

    def _wire(self, job, lease, entries):
        return {"task_id": job["task_id"], "lease": lease, "project_id": job["project_id"], "owner_id": job["owner_id"],
                "capture_epoch": job["capture"]["capture_epoch"],
                "stream_id": job["capture"]["stream_id"], "source": job["capture"]["source"],
                "first_frame": job["first_frame"], "last_frame": job["last_frame"], "use_version": job["use_version"],
                "authorization_version": job["capture"]["authorization_version"], "library_version": job["library_version"],
                "authorization_expires_at": job["until"], "ttl_seconds": max(0, int(job["until"]-self.now())),
                "templates": [{key: val for key, val in row.items() if not key.startswith("_")} for row in entries]}

    def claim(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            agent = self.profiles.member(db, actor, "agent")
            owner, meeting, _, scope, session = self._active_scope(db, agent, mid, value)
            watermark = self._watermark(db, mid, value, session)
            require(value.first_frame % FRAMES_PER_MS == 0 and watermark < value.first_frame <= watermark + MAX_LOOKAHEAD,
                    "只允许本轮未来帧，不读取之前的录音", 409)
            old = _get(db, JOB, mid)
            if old and old["use_version"] == scope["version"]:
                require((old["state"] in {"unknown", "rejected", "accepted"} or old["until"] <= self.now())
                        and value.first_frame >= old["last_frame"], "已领取或已处理的范围不能重新使用", 409)
            now = self.now()
            gallery = self._gallery(db, owner, mid)
            expiry = self._expires(scope, session, gallery, now)
            require(expiry > now+4.0, "本轮识别许可即将到期", 409)
            token = secrets.token_urlsafe(32)
            capture = {key: getattr(value, key) for key in ("capture_epoch", "stream_id", "source", "authorization_version")}
            job = {"task_id": secrets.token_hex(16), "owner_id": owner["id"], "project_id": meeting["project_id"],
                   "agent_id": agent["id"], "meeting_id": mid, "boot": self.wb.boot_id, "state": "running",
                   "use_version": scope["version"], "capture": capture, "first_frame": value.first_frame,
                   "last_frame": value.first_frame + value.frame_count, "until": expiry,
                   "library_version": _digest(gallery), "token_digest": _digest(token)}
            scope.update(capture_epoch=value.capture_epoch, stream_id=value.stream_id)
            self.wb.store._put(db, SCOPE, mid, scope)
            self.wb.store._put(db, JOB, mid, job)
            return self._wire(job, token, gallery)

    def _live_job(self, db, actor, mid, job):
        require(job and job["boot"] == self.wb.boot_id and job["agent_id"] == actor["id"]
                and job["until"] > self.now(), UNAVAILABLE, 404)
        capture = NativeAttributionScope.model_validate(job["capture"])
        agent = self.profiles.member(db, actor, "agent")
        owner, meeting, speech, _, _ = self._active_scope(db, agent, mid, capture, use_version=job["use_version"])
        gallery = self._gallery(db, owner, mid)
        require(hmac.compare_digest(job["library_version"], _digest(gallery)), "已授权声纹档案变更", 409)
        return owner, meeting, speech, gallery

    def _check_lease(self, db, actor, mid, value):
        job = _get(db, JOB, mid)
        require(job and job["state"] == "running" and job["task_id"] == value.task_id
                and hmac.compare_digest(job["token_digest"], _digest(value.lease)), UNAVAILABLE, 404)
        return job, self._live_job(db, actor, mid, job)

    def current(self, actor, mid, value):
        with self.wb.store.read_transaction() as db:
            job, (_, _, _, gallery) = self._check_lease(db, actor, mid, value)
            return self._wire(job, value.lease, gallery)

    def _exact_reference(self, db, owner, meeting, grant, job, ref):
        raw = _get(db, "wb_segment", meeting["id"]+":"+ref.segment_id)
        capture = job["capture"]
        require(raw and raw["stream_id"] == capture["stream_id"] and raw["capture_epoch"] == capture["capture_epoch"]
                and raw["source"] == capture["source"] and raw["revision"] == ref.revision
                and type(raw.get("audio_start_ms")) is int and type(raw.get("audio_end_ms")) is int
                and raw["audio_start_ms"] * FRAMES_PER_MS == job["first_frame"]
                and raw["audio_end_ms"] * FRAMES_PER_MS == job["last_frame"],
                "结果不对应本轮未来授权的精确区间", 409)
        state = self.speaker._review_in(db, owner, meeting, grant, [ref])["items"][0]
        require(state["state"] == "anonymous" and not state.get("review_required"),
                "此段已人工确认或未取得可靠单一来源", 409)
        return state

    def _rejection_key(self, mid, job, candidate):
        return mid + ":" + _digest([job["capture"]["capture_epoch"], job["capture"]["stream_id"], candidate])

    def complete(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            job, (owner, meeting, speech, gallery) = self._check_lease(db, actor, mid, value)
            require(value.first_frame == job["first_frame"] and value.last_frame == job["last_frame"],
                    "声学结果超出本轮授权范围", 409)
            candidate = value.profile_id
            if candidate:
                require(any(entry["profile_id"] == candidate for entry in gallery), UNAVAILABLE, 409)
                self._exact_reference(db, owner, meeting, speech, job, value.reference)
                if _get(db, REJECTION, self._rejection_key(mid, job, candidate)):
                    candidate = None
            job.update(state="suggested" if candidate else "unknown", candidate=candidate,
                       reference=value.reference.model_dump() if candidate else None)
            job.pop("token_digest", None)
            self.wb.store._put(db, JOB, mid, job)
            return {"state": job["state"]}

    def _display(self, db, owner, mid, job):
        agent = _get(db, "member", job["agent_id"])
        require(agent and agent.get("enabled"), UNAVAILABLE, 404)
        real_owner, meeting, speech, gallery = self._live_job(db, agent, mid, job)
        require(real_owner["id"] == owner["id"], UNAVAILABLE, 404)
        ref = AttributionReference.model_validate(job["reference"])
        local = self._exact_reference(db, owner, meeting, speech, job, ref)
        for entry in gallery:
            if entry["profile_id"] != job["candidate"]:
                continue
            sample = _get(db, SAMPLE, entry["sample_id"])
            proof = sample["source"]
            source, auth = self.speaker._owner_grant(db, owner, sample["meeting_id"])
            source_ref = AttributionReference(segment_id=proof["segment_id"], revision=proof["revision"])
            reviewed = self.speaker._review_in(db, owner, source, auth, [source_ref])["items"][0]
            if reviewed["state"] == "confirmed":
                return meeting, speech, local, ref, reviewed["display_name"]
        raise LiveError(UNAVAILABLE, 404)

    def _display_version(self, job, row, name):
        return _digest([job["task_id"], job["library_version"], job["use_version"],
                        row["attribution_version"], job["candidate"], name])

    def status(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            meeting = self.speaker._meeting(db, owner, mid, "owner")
            scope = _get(db, SCOPE, mid)
            if not scope or scope["owner_id"] != owner["id"]:
                return {"state": "off", "use_version": 0}
            version = scope["version"]
            speech = self.speaker._grant(db, meeting)
            if (not speech.get("enabled") or speech["version"] != scope["speech_version"] or
                    scope["mode"] != "live_match" or scope["boot"] != self.wb.boot_id or
                    scope["expires_at"] <= self.now() or meeting["state"] != "active"):
                return {"state": "off", "use_version": version}
            current = _get(db, JOB, mid)
            recording_epochs = [eid for eid, info in meeting.get("capture_epochs", {}).items()
                                if info.get("state") == "recording"]
            if recording_epochs:
                if scope["capture_epoch"] is not None:
                    if any(eid != scope["capture_epoch"] for eid in recording_epochs):
                        return {"state": "needs_reconsent", "use_version": version}
                else:
                    rounds = sorted((info["started_at"], epoch_id)
                                    for epoch_id, info in meeting.get("capture_epochs", {}).items()
                                    if info.get("started_at", 0) >= scope["activated_at"]
                                    and scope["source"] in info.get("sources", ()))
                    if any(not (rounds and rounds[0][1] == eid and (len(rounds) == 1 or rounds[0][0] != rounds[1][0]))
                           for eid in recording_epochs):
                        return {"state": "needs_reconsent", "use_version": version}
            if not current:
                return {"state": "armed", "use_version": version, "expires_at": scope["expires_at"]}
            if current["state"] in {"accepted", "rejected"}:
                return {"state": current["state"], "use_version": version}
            if current["until"] <= self.now():
                # Expiration is not an acoustic decision. Never return stale identity data.
                return {"state": "expired", "use_version": version}
            if current["state"] == "suggested":
                try:
                    _, _, row, ref, name = self._display(db, owner, mid, current)
                except LiveError:
                    return {"state": "stale", "use_version": version}
                return {"state": "suggested", "reference": ref.model_dump(), "display_name": name,
                        "task_id": current["task_id"], "use_version": version,
                        "decision_version": self._display_version(current, row, name)}
            agent = _get(db, "member", current["agent_id"])
            if not agent:
                return {"state": "stale", "use_version": version}
            try:
                self._live_job(db, agent, mid, current)
            except LiveError:
                return {"state": "stale", "use_version": version}
            return {"state": current["state"], "use_version": version}

    def decide(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            job = _get(db, JOB, mid)
            require(job and job["task_id"] == value.task_id and job["state"] == "suggested"
                    and job["owner_id"] == owner["id"], UNAVAILABLE, 404)
            meeting, speech, row, ref, name = self._display(db, owner, mid, job)
            require(hmac.compare_digest(value.decision_version, self._display_version(job, row, name)),
                    "当前建议已变化，请重新核对", 409)
            if value.action == "reject":
                key = self._rejection_key(mid, job, job["candidate"])
                self.wb.store._put(db, REJECTION, key, {"project_id": job["project_id"], "rejected": True})
                job["state"] = "rejected"
            else:
                before = self.speaker._label(db, meeting, ref)
                change = self.speaker._write_attribution(db, meeting, speech, ref, before,
                    display_name=name, manual_group=row.get("manual_group"), basis=row)
                self.speaker._save_operation(db, owner, meeting, speech, "qa-live-"+job["task_id"],
                                             {"action": "confirm", "task_id": job["task_id"]}, [ref], [before], [change])
                job["state"] = "accepted"
            job.pop("candidate", None)
            self.wb.store._put(db, JOB, mid, job)
            return {"state": job["state"]}


def register_speaker_live_match_qa(app, profiles, body, native_token):
    if not (app.config.get("TESTING") and app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST")
            and app.config.get("WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST") and profiles.speaker.experimental
            and isinstance(native_token, str) and len(native_token) >= 12):
        return
    service = SpeakerLiveMatchQA(profiles)
    app.extensions["speaker_live_match_qa"] = profiles.wb.speaker_live_match_qa = service

    def owner():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", UNAVAILABLE, 404)
        return g.member

    def native():
        token = request.headers.get("X-Vera-Speaker-Vault-Token", "")
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "agent"
                and hmac.compare_digest(token.encode(), native_token.encode()), UNAVAILABLE, 404)
        return g.member

    def public(data):
        return jsonify(data), 200, {"Cache-Control": "no-store"}

    @app.get("/live/v2/meetings/<mid>/speaker-live-match/targets")
    def live_match_qa_targets(mid):
        return public(service.targets(owner(), mid))

    @app.get("/live/v2/meetings/<mid>/speaker-live-match/permission")
    def live_match_qa_permission_status(mid):
        return public(service.permission_status(owner(), mid))

    @app.post("/live/v2/meetings/<mid>/speaker-live-match/permission")
    def live_match_qa_permission(mid):
        return public(service.permission(owner(), mid, body(LivePermission)))

    @app.get("/live/v2/meetings/<mid>/speaker-live-match/status")
    def live_match_qa_status(mid):
        return public(service.status(owner(), mid))

    @app.post("/live/v2/meetings/<mid>/speaker-live-match/decide")
    def live_match_qa_decide(mid):
        return public(service.decide(owner(), mid, body(LiveDecision)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-live-match/claim")
    def live_match_qa_claim(mid):
        return public(service.claim(native(), mid, body(LiveClaim)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-live-match/current")
    def live_match_qa_current(mid):
        return public(service.current(native(), mid, body(LiveLease)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-live-match/complete")
    def live_match_qa_complete(mid):
        return public(service.complete(native(), mid, body(LiveComplete)))
