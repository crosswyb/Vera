"""Isolated, non-acoustic attribution for the gated speaker-memory prototype.

This register neither accepts voice features nor writes to utterances, generic
events, public snapshots, summary inputs or the existing export pipeline.
"""

import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.store import require


SPEAKER_GRANT = "wb_speaker_local_grant"
SPEAKER_SESSION = "wb_speaker_native_session"
SPEAKER_WINDOW = "wb_speaker_stable_window"
TRACK = Literal["microphone", "system"]
MAX_CAPTURE_MS = 6 * 60 * 60 * 1000
MAX_LEASE_SECONDS = MAX_CAPTURE_MS // 1000
MAX_WINDOW_MS = 60_000
MAX_WINDOWS_PER_SCOPE = 8000
MAX_WINDOWS_PER_PAGE = 600
LOCAL_CLIENTS = {"127.0.0.1", "::1"}
UNAVAILABLE = "本场发言人标注不可用"


class AttributionPermission(Contract):
    expected_version: int = Field(ge=0)
    enabled: bool


class NativeAttributionScope(Contract):
    capture_epoch: str = Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")
    source: TRACK
    stream_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,112}$")
    authorization_version: int = Field(ge=1)


class StableInterval(Contract):
    start_ms: int = Field(ge=0, lt=MAX_CAPTURE_MS)
    end_ms: int = Field(gt=0, le=MAX_CAPTURE_MS)
    quality: Literal["speech", "overlap", "gap", "echo", "unconfirmed"]
    anonymous_group: str | None = Field(default=None, pattern=r"^g[1-9][0-9]{0,3}$")

    @model_validator(mode="after")
    def consistent(self):
        if self.start_ms >= self.end_ms or (self.quality == "speech") != bool(self.anonymous_group):
            raise ValueError("unstable or inconsistent attribution interval")
        return self


class NativeAttributionWindow(NativeAttributionScope):
    lease: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    window_number: int = Field(ge=1, le=MAX_WINDOWS_PER_SCOPE)
    start_ms: int = Field(ge=0, lt=MAX_CAPTURE_MS)
    end_ms: int = Field(gt=0, le=MAX_CAPTURE_MS)
    intervals: list[StableInterval] = Field(max_length=64)

    @model_validator(mode="after")
    def contained(self):
        if not 0 < self.end_ms - self.start_ms <= MAX_WINDOW_MS:
            raise ValueError("attribution window is out of range")
        if any(not self.start_ms <= record.start_ms < record.end_ms <= self.end_ms for record in self.intervals):
            raise ValueError("attribution interval is outside its window")
        return self


class AttributionReference(Contract):
    segment_id: str = Field(min_length=1, max_length=240)
    revision: int = Field(ge=1)


class AttributionReview(Contract):
    refs: list[AttributionReference] = Field(max_length=120)


def _get(db, kind, key):
    row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def _delete_ranges(db, project, mid):
    db.execute("""DELETE FROM records WHERE kind IN (?, ?) AND id>=? AND id<?
                  AND json_extract(data,'$.project_id')=?""",
               (SPEAKER_SESSION, SPEAKER_WINDOW, mid + ":", mid + ";", project))


def remove_meeting_attributions(db, mid, project):
    """Run inside the initial meeting deletion fence, even when feature is off."""
    _delete_ranges(db, project, mid)
    db.execute("DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.project_id')=?",
               (SPEAKER_GRANT, mid, project))


class SpeakerAttribution:
    def __init__(self, wb, *, experimental=False):
        self.wb = wb
        self.experimental = experimental

    def _meeting(self, db, actor, mid, role):
        # Identical errors for denied role, unknown or foreign meeting, and
        # deletion. Never attach the legacy meeting's state to this response.
        require(self.experimental and actor.get("role") == role, UNAVAILABLE, 404)
        member = _get(db, "member", actor["id"])
        require(member and member.get("enabled") and member.get("role") == role, UNAVAILABLE, 404)
        meeting = _get(db, "wb_meeting", mid)
        require(meeting and meeting["project_id"] == member["project_id"] and
                meeting["state"] in {"active", "ended"} and meeting.get("input_kind", "live") == "live"
                and meeting.get("data_scope") == "synthetic" and meeting.get("mode") != "demo", UNAVAILABLE, 404)
        return meeting

    def _grant(self, db, meeting):
        grant = _get(db, SPEAKER_GRANT, meeting["id"])
        if grant and grant.get("project_id") == meeting["project_id"]:
            return grant
        return {"version": 0, "enabled": False}

    def configure(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            meeting = self._meeting(db, actor, mid, "owner")
            old = self._grant(db, meeting)
            require(old["version"] == change.expected_version, "授权状态已更新，请刷新后操作", 409)
            if not change.enabled and not old["enabled"]:
                # Disabling an untouched meeting is a no-op.
                return {"authorization_version": old["version"], "state": "off"}
            if change.enabled:
                require(meeting["state"] == "active" and
                        not any(e.get("state") == "recording" for e in meeting.get("capture_epochs", {}).values())
                        and not any(r.get("state") == "recording" for r in meeting.get("recordings", ())),
                        "目前仅可在下一轮录音开始前确认分人，不会补算已录内容", 409)
            # Increment before accepting any further native result. In this
            # synthetic foundation no manual attribution survives an off/on.
            _delete_ranges(db, meeting["project_id"], mid)
            grant = {"project_id": meeting["project_id"], "version": old["version"] + 1, "enabled": change.enabled,
                     "owner_id": actor["id"], "activated_at": time.time()}
            self.wb.store._put(db, SPEAKER_GRANT, mid, grant)
            return self._public_state(grant)

    @staticmethod
    def _public_state(grant):
        return {"authorization_version": grant["version"],
                "state": "meeting_only" if grant["enabled"] else "off"}

    @staticmethod
    def _capture(meeting, value):
        epoch = meeting.get("capture_epochs", {}).get(value.capture_epoch) or {}
        require(meeting["state"] == "active" and epoch.get("state") == "recording"
                and value.source in epoch.get("sources", ())
                and value.stream_id == f"{value.source}-{value.capture_epoch}"
                and any(r.get("epoch") == value.capture_epoch and r.get("source") == value.source
                        and r.get("state") == "recording" for r in meeting.get("recordings", ())),
                "本轮音源已停止或不匹配", 409)
        return epoch

    def _live_grant(self, db, meeting, value):
        grant = self._grant(db, meeting)
        owner = _get(db, "member", grant.get("owner_id", "")) if grant.get("enabled") else None
        require(grant["enabled"] and grant["version"] == value.authorization_version
                and owner and owner.get("enabled") and owner.get("role") == "owner"
                and owner.get("project_id") == meeting["project_id"],
                "本轮分人授权已停止或失效", 409)
        return grant

    @staticmethod
    def _session_key(mid, value):
        return f"{mid}:{value.capture_epoch}:{value.source}"

    def open_session(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            meeting = self._meeting(db, actor, mid, "agent")
            epoch = self._capture(meeting, value)
            grant = self._live_grant(db, meeting, value)
            require(epoch.get("started_at", 0) >= grant["activated_at"] and not epoch.get("observed_audio"),
                    "录音已开始，不能为过去区间补开本轮授权", 409)
            key = self._session_key(mid, value)
            require(_get(db, SPEAKER_SESSION, key) is None, "本轨已领取分人会话", 409)
            lease = secrets.token_urlsafe(32)
            session = {**value.model_dump(), "project_id": meeting["project_id"], "boot": self.wb.boot_id,
                       "agent_id": actor["id"], "lease_digest": hashlib.sha256(lease.encode()).hexdigest(),
                       "valid_until": time.time() + MAX_LEASE_SECONDS, "last_window": 0, "through_ms": 0}
            self.wb.store._put(db, SPEAKER_SESSION, key, session)
            return {"lease": lease, "authorization_version": value.authorization_version}

    def accept_window(self, actor, mid, value):
        with self.wb.store.transaction() as db:
            meeting = self._meeting(db, actor, mid, "agent")
            self._capture(meeting, value)
            self._live_grant(db, meeting, value)
            key = self._session_key(mid, value)
            session = _get(db, SPEAKER_SESSION, key)
            require(session and session["project_id"] == meeting["project_id"]
                    and session["authorization_version"] == value.authorization_version
                    and session["agent_id"] == actor["id"] and session["boot"] == self.wb.boot_id
                    and session["valid_until"] > time.time()
                    and hmac.compare_digest(session["lease_digest"], hashlib.sha256(value.lease.encode()).hexdigest()),
                    "本轮分人会话已失效，请重新开始录音", 409)
            window_key = f"{key}:{value.window_number:06d}"
            payload = value.model_dump(exclude={"lease"})
            record = {**payload, "project_id": meeting["project_id"]}
            previous = _get(db, SPEAKER_WINDOW, window_key)
            if previous is not None:
                require({key: previous.get(key) for key in record} == record, "相同分人窗口携带不同内容", 409)
                return {"state": "duplicate"}
            require(value.window_number > session["last_window"] and value.start_ms >= session["through_ms"],
                    "分人窗口过期或覆盖既有区间", 409)
            # Until the native frame receipt is wired, commit only what this
            # exact captured stream has already made durable in Workbench.
            # A worker arriving early must wait out of band or discard the gap;
            # the audio producer does not wait on this endpoint.
            prefix = f"{mid}:{value.capture_epoch}:{value.stream_id}:"
            through = db.execute("""
                SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
                WHERE kind='wb_segment' AND id>=? AND id<?
                AND json_extract(data,'$.type')='transcript.final'
                AND json_extract(data,'$.transcript_disputed') IS NOT 1
            """, (prefix, prefix[:-1] + ";")).fetchone()[0]
            require(type(through) is int and value.end_ms <= through, "分人区间尚无本轨已保存的时间依据", 409)
            missing = value.window_number - session["last_window"] - 1
            if missing or value.start_ms > session["through_ms"]:
                record.update(gap_begin_ms=session["through_ms"],
                              gap_end_ms=value.start_ms if value.start_ms > session["through_ms"] else value.end_ms)
            session.update(last_window=value.window_number, through_ms=value.end_ms)
            self.wb.store._put(db, SPEAKER_WINDOW, window_key, record)
            self.wb.store._put(db, SPEAKER_SESSION, key, session)
            return {"state": "accepted", "missing_windows": missing}

    def review(self, actor, mid, review):
        with self.wb.store.read_transaction() as db:
            meeting = self._meeting(db, actor, mid, "owner")
            grant = self._grant(db, meeting)
            result = {**self._public_state(grant), "items": []}
            if not grant["enabled"] or grant.get("owner_id") != actor["id"] or not review.refs:
                return result
            keys = tuple(mid + ":" + ref.segment_id for ref in review.refs)
            placeholders = ",".join("?" for _ in keys)
            originals = {row[0]: json.loads(row[1]) for row in db.execute(
                f"SELECT id,data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})", keys)}
            segments_by_scope = defaultdict(list)
            for key, ref in zip(keys, review.refs):
                row = originals.get(key) or {}
                if (row.get("meeting_id") != mid or row.get("type") != "transcript.final"
                        or row.get("revision") != ref.revision or row.get("transcript_disputed")):
                    result["items"].append({"segment_id": ref.segment_id, "revision": ref.revision, "state": "stale"})
                elif (row.get("capture_epoch") == "manual" or row.get("source") not in {"microphone", "system"}
                        or not 0 <= (row.get("audio_start_ms") or 0) < (row.get("audio_end_ms") or 0)):
                    result["items"].append({"segment_id": ref.segment_id, "revision": ref.revision, "state": "unavailable"})
                else:
                    segments_by_scope[row["capture_epoch"], row["source"]].append(row)
            items = {(r["segment_id"], r["revision"]): r for r in result["items"]}
            for (epoch, source), segments in segments_by_scope.items():
                prefix = f"{mid}:{epoch}:{source}:"
                windows = [json.loads(row[0]) for row in db.execute("""
                    SELECT data FROM records WHERE kind=? AND id>=? AND id<?
                    AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.authorization_version')=?
                    AND json_extract(data,'$.end_ms')>?
                    AND COALESCE(json_extract(data,'$.gap_begin_ms'),json_extract(data,'$.start_ms'))<?
                    ORDER BY id LIMIT ?
                """, (SPEAKER_WINDOW, prefix, prefix[:-1] + ";", meeting["project_id"], grant["version"],
                      min(s["audio_start_ms"] for s in segments), max(s["audio_end_ms"] for s in segments),
                      MAX_WINDOWS_PER_PAGE + 1))]
                for segment in segments:
                    key = (segment["segment_id"], segment["revision"])
                    gaps = meeting.get("capture_epochs", {}).get(epoch, {}).get("gaps", ())
                    state = _display(segment, windows, gaps) if len(windows) <= MAX_WINDOWS_PER_PAGE else {"state": "unavailable"}
                    items[key] = {"segment_id": key[0], "revision": key[1],
                                  **state}
            result["items"] = [items[ref.segment_id, ref.revision] for ref in review.refs]
            return result


def _display(segment, windows, gaps):
    start, end = segment["audio_start_ms"], segment["audio_end_ms"]
    for gap in gaps:
        if gap.get("source") not in {None, segment["source"]}:
            continue
        left, right = gap.get("start_ms"), gap.get("end_ms")
        if type(left) is not int or type(right) is not int or (left < end and start < right):
            return {"state": "unresolved"}
    unreliable = False
    groups, clipped = set(), []
    for window in windows:
        if window["stream_id"] != segment["stream_id"]:
            continue
        if "gap_begin_ms" in window and window["gap_begin_ms"] < end and start < window["gap_end_ms"]:
            unreliable = True
        for part in window["intervals"]:
            left, right = max(part["start_ms"], start), min(part["end_ms"], end)
            if left >= right:
                continue
            if part["quality"] == "overlap":
                return {"state": "multiple"}
            if part["quality"] != "speech":
                unreliable = True
                continue
            groups.add(part["anonymous_group"])
            clipped.append((left, right))
    # A dominant speaker is not enough if there is credible turn-taking.
    if len(groups) > 1:
        return {"state": "multiple"}
    covered, prior = 0, start
    for left, right in sorted(clipped):
        covered += max(0, right - max(prior, left))
        prior = max(prior, right)
    if not unreliable and len(groups) == 1 and covered * 100 >= (end - start) * 85:
        return {"state": "anonymous", "group": next(iter(groups))}
    return {"state": "unresolved"}


def register_speaker_attribution(app, wb, body):
    # This enables only known synthetic fixtures. Real users cannot activate
    # an unmeasured model through backend configuration or a generic ASR token.
    experimental = bool(app.config.get("TESTING") and app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST"))
    service = SpeakerAttribution(wb, experimental=experimental)
    if not experimental:
        return
    token = app.config.get("WORKBENCH_SPEAKER_TEST_TOKEN", "")

    def local(role):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == role, UNAVAILABLE, 404)

    def native():
        local("agent")
        presented = request.headers.get("X-Vera-Speaker-Token", "")
        require(token and hmac.compare_digest(presented.encode(), token.encode()), UNAVAILABLE, 404)

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/permissions")
    def speaker_attribution_permissions(mid):
        local("owner")
        return jsonify(service.configure(g.member, mid, body(AttributionPermission)))

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/view")
    def speaker_attribution_view(mid):
        local("owner")
        return jsonify(service.review(g.member, mid, body(AttributionReview)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-attribution/session")
    def speaker_attribution_session(mid):
        native()
        return jsonify(service.open_session(g.member, mid, body(NativeAttributionScope)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-attribution/window")
    def speaker_attribution_window(mid):
        native()
        return jsonify(service.accept_window(g.member, mid, body(NativeAttributionWindow)))
