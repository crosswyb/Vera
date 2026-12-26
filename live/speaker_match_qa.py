"""Single-cut cross-meeting comparison, explicitly gated synthetic QA only.

Native owns all PCM, models, embeddings and scores. Python only authorizes a
sealed source and opaque vault references, then validates the proposed state
against fresh consent, confirmed source and current vault inventory.
"""
import hmac
import json
import secrets
import time
from hashlib import sha256
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.speaker_attribution import AttributionReference, LOCAL_CLIENTS, UNAVAILABLE, _get
from live.speaker_profiles import OPAQUE, PROFILE, SAMPLE, _active_samples, _all
from live.store import LiveError, require

JOB = "wb_speaker_match_qa_job"
REJECTION = "wb_speaker_match_qa_rejection"
QA_WINDOW = 45
MAX_GALLERY = 40
MAX_REJECTIONS = 32


def _hash(text):
    return sha256(text.encode()).hexdigest()


def _fingerprint(value):
    return _hash(json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False))


class MatchRequest(Contract):
    reference: AttributionReference
    expected_match_version: int = Field(ge=0)
    confirm_archived_compare: Literal[True]


class ArchiveWithdrawal(Contract):
    task_id: str = Field(pattern=OPAQUE)


class ClaimRequest(Contract):
    pass


class LeaseRequest(Contract):
    lease: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class MatchResult(LeaseRequest):
    state: Literal["unknown", "suggested"]
    profile_id: str | None = Field(default=None, pattern=OPAQUE)

    @model_validator(mode="after")
    def present(self):
        if bool(self.profile_id) != (self.state == "suggested"):
            raise ValueError("only a suggested result may identify an opaque profile")
        return self


class OwnerDecision(Contract):
    task_id: str = Field(pattern=OPAQUE)
    decision_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["confirm", "reject"]


class SpeakerMatchQA:
    def __init__(self, profiles, now=time.time):
        self.profiles = profiles
        self.speaker = profiles.speaker
        self.wb = profiles.wb
        self.now = now

    def _prerequisites(self, db, owner, mid, ref):
        meeting, speech = self.speaker._owner_grant(db, owner, mid)
        require(meeting["state"] == "ended", UNAVAILABLE, 404)
        review = self.speaker._review_in(db, owner, meeting, speech, [ref])["items"][0]
        # Overlap, time gaps, changed source and human override never supply a
        # query. A transient suggestion does not count as a human lock.
        require(review["state"] == "anonymous" and not review.get("review_required")
                and review.get("source") == "microphone", "本段仍保持匿名，不可用于合成试比对", 409)
        raw = _get(db, "wb_segment", mid + ":" + ref.segment_id)
        epoch = meeting.get("capture_epochs", {}).get(review["epoch"], {})
        tracks = [row for row in meeting.get("recordings", ()) if row["state"] == "saved"
                  and row["epoch"] == review["epoch"] and row["source"] == "microphone"]
        require(raw and len(tracks) == 1 and epoch.get("state") == "complete" and not epoch.get("gaps"),
                "等待独立归档音轨完成", 409)
        track = tracks[0]
        receipt = self.profiles._track_representation(db, meeting, track)
        start, end = raw["audio_start_ms"], raw["audio_end_ms"]
        require(receipt and 0 <= start < end <= track["duration_ms"] and
                (3000 <= end - start <= 8000 or end - start == 10000),
                "此合成试比对仅接受校验过的独立 AAC 音轨和授权区间", 409)
        stream = raw.get("stream_id")
        require(isinstance(stream, str) and 0 < len(stream) <= 112, "缺少可验证的采集流", 409)
        source = {"meeting_id": mid, **ref.model_dump(), "grant": speech["version"], "stream_id": stream,
                  "scope": [review["epoch"], "microphone", review["group"]],
                  "source_range": [start, end], "recording_id": track["id"],
                  "sealed_source": _fingerprint(track["closed_identity"]), "representation": receipt,
                  "archive_directory": meeting["directory"]}
        return meeting, speech, review, source

    def _owners(self, db, agent, task):
        member = self.profiles.member(db, agent, "agent")
        require(task and task["project_id"] == member["project_id"], UNAVAILABLE, 404)
        owner = _get(db, "member", task["owner_id"])
        require(owner and owner.get("enabled") and owner["role"] == "owner" and
                owner["project_id"] == member["project_id"], UNAVAILABLE, 404)
        return owner

    def _library(self, db, agent, job, query):
        # The ordinary eligibility method only permits recording-time "match".
        # Archived comparison never adopts that permission: its distinct source
        # purpose plus this one-time selected B cut are checked independently.
        self._owners(db, agent, job)
        items = []
        samples_by_profile = {}
        sample_by_id = {}
        for sid, sample in _active_samples(db, job["project_id"], state="active"):
            samples_by_profile.setdefault(sample["profile_id"], []).append((sid, sample))
            sample_by_id[sid] = sample
        for pid, profile in _all(db, PROFILE, "project_id", job["project_id"]):
            if profile["state"] != "available" or profile["owner_id"] != job["owner_id"]:
                continue
            for sid, sample in samples_by_profile.get(pid, ()):
                if ("match_archived" in sample["consent"]["purposes"]
                        and job["meeting_id"] in sample["consent"]["match_meetings"]
                        and self.profiles._source_current(db, sample)):
                    items.append({"profile_id": pid, "sample_id": sid, "sample_version": sample["version"],
                                  "inventory_version": profile["inventory_version"]})
        by_profile = {}
        locations = {}
        repeated = query["source_range"][1] - query["source_range"][0] != 10000
        require(len(items) <= MAX_GALLERY, "合成档案超出已校验范围", 409)
        result = []
        for item in sorted(items, key=lambda row: (row["profile_id"], row["sample_id"])):
            sample = sample_by_id[item["sample_id"]]
            source = sample["source"]
            start, end = source["source_range"]
            # A and B must differ. The only exercised operating point is a
            # separately tagged quiet synthetic room microphone and AAC encoder.
            if sample["meeting_id"] == job["meeting_id"] or sample["environment"] != "room":
                continue
            if source["scope"][1] != "microphone" or (end - start != 10000) != repeated:
                continue
            meeting = _get(db, "wb_meeting", sample["meeting_id"])
            recording = next((r for r in meeting.get("recordings", ()) if r["id"] == source["recording_id"]), None)
            if not recording or not self.profiles._track_representation(db, meeting, recording):
                continue
            pid = item["profile_id"]
            identity = (pid, sample["meeting_id"], source["recording_id"])
            prior = locations.setdefault(identity, [])
            if any(start < hi and lo < end for lo, hi in prior):
                raise LiveError("合成档案含重复录音证据", 409)
            prior.append((start, end))
            by_profile[pid] = by_profile.get(pid, 0) + 1
            if by_profile[pid] > 5 or len(by_profile) > 8:
                raise LiveError("合成档案超出已校验范围", 409)
            require(sample.get("vault_physical_version") == item["sample_version"], UNAVAILABLE, 409)
            result.append({**item, "expires_at": sample["consent"]["expires_at"], "repeated": repeated,
                           "grant_version": source["grant"], "_subject": source["subject_generation"]})
        # An incompatible member of the original authorized gallery cannot
        # disappear so as to turn the runner-up into a spurious singleton.
        if set(by_profile) != {item["profile_id"] for item in items}:
            return []
        return result

    def _current(self, db, agent, job):
        owner = self._owners(db, agent, job)
        ref = AttributionReference.model_validate(job["reference"])
        _, _, row, source = self._prerequisites(db, owner, job["meeting_id"], ref)
        require(job["purpose"] == "archived_selected_interval" and job["until"] > self.now()
                and row["attribution_version"] == job["attribution_version"]
                and _fingerprint(source) == job["source_fingerprint"], "会后归档试比对依据已变化", 409)
        library = self._library(db, agent, job, source)
        lookup = _fingerprint(library)
        require(not job.get("library") or job["library"] == lookup, "授权档案已变化", 409)
        expiry = min([job["until"], *(sample["expires_at"] for sample in library)])
        return source, library, lookup, expiry

    @staticmethod
    def _job(db, key):
        row = db.execute("SELECT id,data FROM records WHERE kind=? AND json_extract(data,'$.task_id')=?", (JOB, key)).fetchone()
        return (row[0], json.loads(row[1])) if row else (None, None)

    def can_review(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            try:
                self.speaker._meeting(db, actor, mid, "owner")
                return True
            except LiveError:
                return False

    def targets(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            original, _ = self.speaker._owner_grant(db, owner, mid)
            rows = db.execute("""SELECT id FROM records WHERE kind='wb_meeting' AND id<>?
                AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')='active'
                AND json_extract(data,'$.data_scope')='synthetic' ORDER BY id LIMIT 20""",
                (mid, original["project_id"]))
            targets = []
            for (target,) in rows:
                try:
                    meeting, _ = self.speaker._owner_grant(db, owner, target)
                    targets.append({"meeting_id": target, "title": meeting["title"]})
                except LiveError:
                    continue
            return {"targets": targets}

    def request(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            meeting, _, row, source = self._prerequisites(db, owner, mid, value.reference)
            old = _get(db, JOB, mid)
            version = old["match_version"] if old else 0
            require((not old or old["owner_id"] == owner["id"]) and version == value.expected_match_version,
                    "会后选段授权已更新，请刷新", 409)
            task = secrets.token_hex(16)
            job = {"task_id": task, "project_id": meeting["project_id"], "owner_id": owner["id"],
                   "meeting_id": mid, "reference": value.reference.model_dump(), "match_version": version + 1,
                   "purpose": "archived_selected_interval", "source_fingerprint": _fingerprint(source),
                   "attribution_version": row["attribution_version"], "until": self.now() + QA_WINDOW,
                   "state": "waiting", "boot": self.wb.boot_id}
            self.wb.store._put(db, JOB, mid, job)
            return {"state": "waiting", "task_id": task, "reference": job["reference"], "match_version": version + 1}

    def withdraw(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            self.speaker._meeting(db, owner, mid, "owner")
            job = _get(db, JOB, mid)
            require(job and job["owner_id"] == owner["id"] and job["task_id"] == value.task_id and
                    job["state"] in {"waiting", "running", "suggested", "unknown"}, UNAVAILABLE, 404)
            job.update(state="withdrawn", until=0, match_version=job["match_version"] + 1)
            job.pop("candidate", None)
            job.pop("lease_hash", None)
            self.wb.store._put(db, JOB, mid, job)
            return {"state": "withdrawn", "match_version": job["match_version"]}

    def pending(self, actor):
        with self.wb.store.read_transaction() as db:
            agent = self.profiles.member(db, actor, "agent")
            rows = db.execute("""SELECT data FROM records WHERE kind=?
              AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')='waiting'
              AND json_extract(data,'$.until')>? AND json_extract(data,'$.boot')=? ORDER BY id LIMIT 6""",
              (JOB, agent["project_id"], self.now(), self.wb.boot_id))
            return {"items": [{"task_id": json.loads(row[0])["task_id"]} for row in rows]}

    def _wire(self, lease, job, source, library, expiry):
        return {"lease": lease, "ttl_seconds": max(0, int(min(job["until"], expiry) - self.now())),
                "project_id": job["project_id"], "owner_id": job["owner_id"], "source": source,
                "stream_id": source["stream_id"], "library_version": job["library"],
                "match_version": job["match_version"], "authorization_expires_at": expiry,
                "templates": [{k: row[k] for k in ("profile_id", "sample_id", "sample_version", "expires_at",
                                                  "repeated", "grant_version")}
                              for row in library]}

    def claim(self, actor, task):
        with self.wb.store.transaction() as db:
            mid, job = self._job(db, task)
            require(job and job["state"] == "waiting" and job["boot"] == self.wb.boot_id
                    and job["until"] > self.now(), UNAVAILABLE, 404)
            source, library, digest, expiry = self._current(db, actor, job)
            lease = secrets.token_urlsafe(32)
            job.update(state="running", lease_hash=_hash(lease), agent_id=actor["id"], library=digest)
            self.wb.store._put(db, JOB, mid, job)
            return self._wire(lease, job, source, library, expiry)

    def _running(self, db, actor, task, lease):
        mid, job = self._job(db, task)
        require(job and job["state"] == "running" and job["boot"] == self.wb.boot_id
                and job["agent_id"] == actor["id"] and job["until"] > self.now()
                and hmac.compare_digest(job["lease_hash"], _hash(lease)), UNAVAILABLE, 404)
        return mid, job

    def current(self, actor, task, value):
        with self.wb.store.read_transaction() as db:
            _, job = self._running(db, actor, task, value.lease)
            source, library, _, expiry = self._current(db, actor, job)
            return self._wire(value.lease, job, source, library, expiry)

    def _rejected(self, db, job, source, pid):
        start, end = source["source_range"]
        return db.execute("""SELECT 1 FROM records WHERE kind=? AND id>=? AND id<?
              AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.profile_id')=?
              AND json_extract(data,'$.scope_hash')=? AND json_extract(data,'$.start')<?
              AND json_extract(data,'$.end')>? LIMIT 1""",
              (REJECTION, job["meeting_id"]+":", job["meeting_id"]+";", job["project_id"], pid,
               _fingerprint(source["scope"][:2]), end, start)).fetchone()

    def complete(self, actor, task, value):
        with self.wb.store.transaction() as db:
            mid, job = self._running(db, actor, task, value.lease)
            source, library, _, _ = self._current(db, actor, job)
            candidate = value.profile_id
            if candidate:
                require(any(row["profile_id"] == candidate for row in library),
                        "非本轮授权档案不可发布", 409)
            if candidate and self._rejected(db, job, source, candidate):
                candidate = None
            job.update(state="suggested" if candidate else "unknown", candidate=candidate)
            job.pop("lease_hash", None)
            self.wb.store._put(db, JOB, mid, job)
            return {"state": job["state"]}

    def _candidate(self, db, actor, job):
        agent = _get(db, "member", job.get("agent_id", ""))
        require(agent, UNAVAILABLE, 404)
        source, library, _, _ = self._current(db, agent, job)
        for entry in library:
            if entry["profile_id"] != job["candidate"]:
                continue
            sample = _get(db, SAMPLE, entry["sample_id"])
            data = sample["source"]
            ref = AttributionReference(segment_id=data["segment_id"], revision=data["revision"])
            meeting, grant = self.speaker._owner_grant(db, actor, sample["meeting_id"])
            review = self.speaker._review_in(db, actor, meeting, grant, [ref])["items"][0]
            # Explicit enrolled match permission allows only its current confirmed
            # display spelling, not the prior meeting title, excerpts, or person id.
            if review["state"] == "confirmed":
                return source, review["display_name"]
        raise LiveError(UNAVAILABLE, 404)

    @staticmethod
    def _decision_version(job, name):
        return _fingerprint([job["task_id"], job["source_fingerprint"], job["library"], job["candidate"], name])

    def status(self, actor, mid, selected=None):
        with self.wb.store.read_transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            meeting, _ = self.speaker._owner_grant(db, owner, mid)
            if meeting["state"] != "ended":
                return {"state": "unavailable", "match_version": 0}
            job = _get(db, JOB, mid)
            if job and job["owner_id"] != actor["id"]:
                return {"state": "unavailable"}
            version = job["match_version"] if job else 0
            if (not job or job["boot"] != self.wb.boot_id
                    or (selected and selected.model_dump() != job["reference"])):
                return {"state": "idle", "match_version": version}
            if job["state"] in {"accepted", "rejected", "unknown", "withdrawn"} or job["until"] <= self.now():
                state = job["state"] if job["state"] in {"accepted", "rejected", "withdrawn"} else "unknown"
                return {"state": state, "reference": job["reference"], "match_version": version}
            try:
                ref = AttributionReference.model_validate(job["reference"])
                _, _, row, source = self._prerequisites(db, owner, mid, ref)
                if (row["attribution_version"], _fingerprint(source)) != (
                        job["attribution_version"], job["source_fingerprint"]):
                    return {"state": "unavailable", "match_version": version}
                public = {"state": "waiting", "task_id": job["task_id"], "reference": job["reference"], "match_version": version}
                if job["state"] == "suggested":
                    _, name = self._candidate(db, owner, job)
                    public.update(state="suggested", display_name=name, decision_version=self._decision_version(job, name))
                return public
            except LiveError:
                return {"state": "unavailable", "match_version": version}

    def decide(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            owner = self.profiles.member(db, actor, "owner")
            job = _get(db, JOB, mid)
            require(job and job["owner_id"] == owner["id"] and job["state"] == "suggested"
                    and job["task_id"] == value.task_id and job["boot"] == self.wb.boot_id
                    and job["until"] > self.now(), UNAVAILABLE, 404)
            source, name = self._candidate(db, owner, job)
            require(hmac.compare_digest(value.decision_version, self._decision_version(job, name)),
                    "所见建议已变化，请刷新", 409)
            if value.action == "reject":
                count = db.execute("SELECT count(*) FROM records WHERE kind=? AND id>=? AND id<?",
                                   (REJECTION, mid+":", mid+";")).fetchone()[0]
                require(count < MAX_REJECTIONS, "合成试比对已达本场拒绝上限", 409)
                start, end = source["source_range"]
                self.wb.store._put(db, REJECTION, mid+":"+value.task_id, {
                    "project_id": job["project_id"], "profile_id": job["candidate"], "scope_hash": _fingerprint(source["scope"][:2]),
                    "start": start, "end": end})
                job["state"] = "rejected"
            else:
                ref = AttributionReference.model_validate(job["reference"])
                meeting, grant, row, _ = self._prerequisites(db, owner, mid, ref)
                before = self.speaker._label(db, meeting, ref)
                changed = self.speaker._write_attribution(db, meeting, grant, ref, before, display_name=name,
                                                          manual_group=row.get("manual_group"), basis=row)
                self.speaker._save_operation(db, owner, meeting, grant, "qa-match-"+value.task_id,
                    {"task_id": value.task_id, "action": "confirm"}, [ref], [before], [changed])
                job["state"] = "accepted"
            job.pop("candidate", None)
            self.wb.store._put(db, JOB, mid, job)
            return {"state": job["state"]}


def remove_match_qa_meeting(db, mid, project):
    from live.speaker_live_match_qa import remove_live_match_qa

    remove_live_match_qa(db, mid, project)
    db.execute("""DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.project_id')=?""",
               (JOB, mid, project))
    db.execute("""DELETE FROM records WHERE kind=? AND id>=? AND id<? AND json_extract(data,'$.project_id')=?""",
               (REJECTION, mid+":", mid+";", project))


def register_speaker_match_qa(app, profiles, body, native_token):
    if not (app.config.get("TESTING") and app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST")
            and app.config.get("WORKBENCH_SPEAKER_MATCH_QA_TEST")
            and profiles.speaker.experimental and isinstance(native_token, str) and len(native_token) >= 12):
        return
    qa = SpeakerMatchQA(profiles)
    app.extensions["speaker_match_qa"] = profiles.wb.speaker_match_qa = qa

    def owner():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", UNAVAILABLE, 404)
        return g.member

    def host():
        token = request.headers.get("X-Vera-Speaker-Vault-Token", "")
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "agent"
                and hmac.compare_digest(token.encode(), native_token.encode()), UNAVAILABLE, 404)
        return g.member

    def view(data):
        return jsonify(data), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-match/request")
    def speaker_match_qa_request(mid):
        return view(qa.request(owner(), mid, body(MatchRequest)))

    @app.get("/live/v2/meetings/<mid>/speaker-match/status")
    def speaker_match_qa_status(mid):
        actor = owner()
        segment, revision = request.args.get("segment_id"), request.args.get("revision", type=int)
        provided = "segment_id" in request.args or "revision" in request.args
        selected = AttributionReference(segment_id=segment, revision=revision) if provided else None
        return view(qa.status(actor, mid, selected))

    @app.get("/live/v2/meetings/<mid>/speaker-match/targets")
    def speaker_match_qa_targets(mid):
        return view(qa.targets(owner(), mid))

    @app.post("/live/v2/meetings/<mid>/speaker-match/withdraw")
    def speaker_match_qa_withdraw(mid):
        return view(qa.withdraw(owner(), mid, body(ArchiveWithdrawal)))

    @app.post("/live/v2/meetings/<mid>/speaker-match/decide")
    def speaker_match_qa_decide(mid):
        return view(qa.decide(owner(), mid, body(OwnerDecision)))

    @app.get("/internal/live/v2/speaker-match/pending")
    def speaker_match_qa_pending():
        return view(qa.pending(host()))

    @app.post("/internal/live/v2/speaker-match/<task>/claim")
    def speaker_match_qa_claim(task):
        actor = host()
        body(ClaimRequest)
        return view(qa.claim(actor, task))

    @app.post("/internal/live/v2/speaker-match/<task>/current")
    def speaker_match_qa_current(task):
        return view(qa.current(host(), task, body(LeaseRequest)))

    @app.post("/internal/live/v2/speaker-match/<task>/complete")
    def speaker_match_qa_complete(task):
        return view(qa.complete(host(), task, body(MatchResult)))
