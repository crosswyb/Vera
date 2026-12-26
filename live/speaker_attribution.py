"""Isolated, non-acoustic attribution for the gated speaker-memory prototype.

This register neither accepts voice features nor writes to utterances, generic
events, public snapshots, summary inputs or the existing export pipeline.
"""

from bisect import bisect_left
import hashlib
import heapq
import hmac
import json
import secrets
import sqlite3
import time
import unicodedata
from collections import defaultdict
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.store import WB_SEG_LEGACY_STREAM_WHERE, LiveError, require
from live.speaker_restore_fence import install_speaker_restore_fence, require_current_speaker_state
from live.speaker_subject_binding import invalidate_source


SPEAKER_GRANT = "wb_speaker_local_grant"
SPEAKER_SESSION = "wb_speaker_native_session"
SPEAKER_WINDOW = "wb_speaker_stable_window"
SPEAKER_LABEL = "wb_speaker_local_label"
SPEAKER_PREVIEW = "wb_speaker_local_preview"
SPEAKER_OP = "wb_speaker_local_operation"
TRACK = Literal["microphone", "system"]
MAX_CAPTURE_MS = 6 * 60 * 60 * 1000
MAX_LEASE_SECONDS = MAX_CAPTURE_MS // 1000
MAX_WINDOW_MS = 60_000
MAX_WINDOWS_PER_SCOPE = 8000
MAX_WINDOWS_PER_PAGE = 600
MAX_OPERATIONS = 1024
PREVIEW_SECONDS = 120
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
    quality: Literal["speech", "silence", "overlap", "gap", "echo", "unconfirmed"]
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


class AttributionPreview(Contract):
    refs: list[AttributionReference] = Field(min_length=1, max_length=120)
    action: Literal["label", "clear", "split", "merge"]
    display_name: str | None = Field(default=None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def bounded_name(self):
        if self.action != "label":
            if self.display_name is not None:
                raise ValueError("a name is only accepted for explicit naming")
            return self
        if not self.display_name or not self.display_name.strip() or any(
            unicodedata.category(c).startswith("C") for c in self.display_name
        ):
            raise ValueError("invalid local display name")
        self.display_name = self.display_name.strip()
        return self


class AttributionApply(Contract):
    preview_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{16,64}$")


class AttributionUndo(Contract):
    previous_operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{16,64}$")
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{16,64}$")


def _get(db, kind, key):
    row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def _stream_audio_end_ms(db, mid, scope, *, final_only):
    """Use the covering index without moving the durable stream boundary."""
    prefix = f"{mid}:{scope.capture_epoch}:{scope.stream_id}"
    where_final = """
        AND json_extract(data,'$.type')='transcript.final'
        AND json_extract(data,'$.transcript_disputed') IS NOT 1
    """ if final_only else ""
    # The composite key predates the redundant JSON fields. A downgraded
    # writer can omit them, and a conflicting value cannot authorize a window
    # on another track. Only exceptional rows use the sparse legacy index.
    params = {"mid": mid, "epoch": scope.capture_epoch, "stream": scope.stream_id,
              "lo": prefix + ":", "hi": prefix + ";"}
    query = f"""
        SELECT MAX(end_ms) FROM (
            SELECT MAX(json_extract(data,'$.audio_end_ms')) AS end_ms FROM records
            INDEXED BY idx_wb_seg_stream_audio_end
            WHERE kind='wb_segment'
              AND json_extract(data,'$.meeting_id')=:mid
              AND json_extract(data,'$.capture_epoch')=:epoch
              AND json_extract(data,'$.stream_id')=:stream
              AND json_extract(data,'$.audio_end_ms') IS NOT NULL
              AND id>=:lo AND id<:hi {where_final}
            UNION ALL
            SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
            INDEXED BY idx_wb_seg_stream_legacy
            WHERE {WB_SEG_LEGACY_STREAM_WHERE}
              AND id>=:lo AND id<:hi {where_final}
        )
    """
    try:
        return db.execute(query, params).fetchone()[0]
    except sqlite3.OperationalError as exc:
        # Older restored stores may not have the indexes yet.
        if not str(exc).startswith("no such index: idx_wb_seg_stream_"):
            raise
        return db.execute(f"""
            SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
            WHERE kind='wb_segment' AND id>=:lo AND id<:hi {where_final}
        """, params).fetchone()[0]


def _delete_ranges(db, project, mid):
    db.execute("""DELETE FROM records WHERE kind IN (?, ?, ?, ?, ?) AND id>=? AND id<?
                  AND json_extract(data,'$.project_id')=?""",
               (SPEAKER_SESSION, SPEAKER_WINDOW, SPEAKER_LABEL, SPEAKER_PREVIEW, SPEAKER_OP,
                mid + ":", mid + ";", project))


def remove_meeting_attributions(db, mid, project):
    """Run inside the initial meeting deletion fence, even when feature is off."""
    from live.speaker_confirmed_evidence import remove_meeting_confirmed_evidence

    _delete_ranges(db, project, mid)
    remove_meeting_confirmed_evidence(db, mid, project)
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
        require_current_speaker_state(self.wb.store, db)
        member = _get(db, "member", actor["id"])
        require(member and member.get("enabled") and member.get("role") == role, UNAVAILABLE, 404)
        project = _get(db, "project", member["project_id"])
        require(project and project.get("data_scope")=="synthetic",UNAVAILABLE,404)
        meeting = _get(db, "wb_meeting", mid)
        require(meeting and meeting["project_id"] == member["project_id"] and
                meeting["state"] in {"active", "ended"} and meeting.get("input_kind", "live") == "live"
                and meeting.get("data_scope") == "synthetic" and meeting.get("mode") != "demo", UNAVAILABLE, 404)
        return meeting

    def review_version(self, actor, mid):
        if not self.experimental or actor.get("role") != "owner":
            return None
        with self.wb.store.read_transaction() as db:
            try:
                meeting = self._meeting(db, actor, mid, "owner")
            except LiveError:
                return None
            grant = self._grant(db, meeting)
            owner = grant.get("owner_id")
            return grant["version"] if not owner or owner == actor["id"] else None

    def _grant(self, db, meeting):
        grant = _get(db, SPEAKER_GRANT, meeting["id"])
        if grant and grant.get("project_id") == meeting["project_id"]:
            return grant
        return {"version": 0, "enabled": False}

    def configure(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            meeting = self._meeting(db, actor, mid, "owner")
            old = self._grant(db, meeting)
            require(not old.get("owner_id") or old["owner_id"] == actor["id"], UNAVAILABLE, 404)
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
            if profiles := getattr(self.wb, "speaker_profiles", None):
                # Invalidate independently recorded compare permission and all
                # source-derived/in-flight samples in this same transaction.
                profiles.invalidate_meeting(db, mid, meeting["project_id"])
            from live.speaker_confirmed_evidence import retire_meeting_confirmed_links
            from live.speaker_subject_binding import remove_meeting_bindings
            retire_meeting_confirmed_links(db, self.wb, mid, meeting["project_id"])
            if getattr(self.wb, "speaker_match_qa", None):
                from live.speaker_match_qa import remove_match_qa_meeting

                remove_match_qa_meeting(db, mid, meeting["project_id"])
            remove_meeting_bindings(db, meeting["project_id"], mid)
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
            through = _stream_audio_end_ms(db, mid, value, final_only=True)
            require(type(through) is int and value.end_ms <= through, "分人区间尚无本轨已保存的时间依据", 409)
            missing = value.window_number - session["last_window"] - 1
            if missing or value.start_ms > session["through_ms"]:
                record.update(gap_begin_ms=session["through_ms"],
                              gap_end_ms=value.start_ms if value.start_ms > session["through_ms"] else value.end_ms)
            session.update(last_window=value.window_number, through_ms=value.end_ms)
            self.wb.store._put(db, SPEAKER_WINDOW, window_key, record)
            self.wb.store._put(db, SPEAKER_SESSION, key, session)
            return {"state": "accepted", "missing_windows": missing}

    @staticmethod
    def _label(db, meeting, ref):
        row = _get(db, SPEAKER_LABEL, meeting["id"] + ":" + ref.segment_id)
        if row and row.get("project_id") == meeting["project_id"]:
            return row
        return None

    def review(self, actor, mid, review):
        with self.wb.store.read_transaction() as db:
            meeting = self._meeting(db, actor, mid, "owner")
            grant = self._grant(db, meeting)
            result = self._review_in(db, actor, meeting, grant, review.refs)
            if evidence := getattr(self.wb,"speaker_confirmed_evidence",None):
                evidence.write_link_versions(db,actor,meeting,result["items"])
            return result

    def _review_in(self, db, actor, meeting, grant, refs, *, prefetched_segments=None):
        mid = meeting["id"]
        if grant.get("owner_id") and grant["owner_id"] != actor["id"]:
            return {"authorization_version": 0, "state": "off", "items": []}
        result = {**self._public_state(grant), "items": []}
        if not grant["enabled"] or grant.get("owner_id") != actor["id"] or not refs:
            return result
        keys = tuple(mid + ":" + ref.segment_id for ref in refs)
        if prefetched_segments is not None:
            originals = prefetched_segments
        else:
            originals = {}
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for row in db.execute(
                    f"SELECT id,data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})", chunk
                ):
                    originals[row[0]] = json.loads(row[1])
        segments_by_scope = defaultdict(list)
        for key, ref in zip(keys, refs):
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
            gaps = meeting.get("capture_epochs", {}).get(epoch, {}).get("gaps", ())
            segments.sort(key=lambda row: (row["audio_start_ms"], row["audio_end_ms"]))
            for segment, state in self._review_windows(db, meeting, grant, prefix, gaps, segments):
                key = (segment["segment_id"], segment["revision"])
                items[key] = {"segment_id": key[0], "revision": key[1],
                              "source": source, "epoch": epoch, **state}
        project_id = meeting["project_id"]
        labels_by_key = {}
        if len(keys) <= 500:
            unique_keys = tuple(dict.fromkeys(keys))
            placeholders = ",".join("?" for _ in unique_keys)
            for lid, lraw in db.execute(
                f"SELECT id,data FROM records WHERE kind=? AND id IN ({placeholders})",
                (SPEAKER_LABEL, *unique_keys),
            ):
                lrow = json.loads(lraw)
                if lrow.get("project_id") == project_id:
                    labels_by_key[lid] = lrow
        else:
            for lid, lraw in db.execute(
                "SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?",
                (SPEAKER_LABEL, mid + ":", mid + ";"),
            ):
                lrow = json.loads(lraw)
                if lrow.get("project_id") == project_id:
                    labels_by_key[lid] = lrow
        result["items"] = []
        for key, ref in zip(keys, refs):
            item = items[ref.segment_id, ref.revision]
            label = labels_by_key.get(key)
            item["attribution_version"] = label["version"] if label else 0
            if label and label["revision"] == ref.revision and label["authorization_version"] == grant["version"]:
                if item["state"] == "anonymous" and label.get("acoustic_basis") == self._acoustic_basis(item):
                    if label["manual_group"]:
                        item["manual_group"] = label["manual_group"]
                    if label.get("display_name") is not None:
                        item.update(state="confirmed", display_name=label["display_name"])
                elif label.get("manual_group") or label.get("display_name") is not None:
                    item["review_required"] = True  # no name from an invalidated or incomplete basis
            result["items"].append(item)
        return result

    def _review_windows(self, db, meeting, grant, prefix, gaps, segments):
        min_start = segments[0]["audio_start_ms"]
        max_end = max(s["audio_end_ms"] for s in segments)
        windows = [json.loads(row[0]) for row in db.execute("""
            SELECT data FROM records WHERE kind=? AND id>=? AND id<?
            AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.authorization_version')=?
            AND json_extract(data,'$.end_ms')>?
            AND COALESCE(json_extract(data,'$.gap_begin_ms'),json_extract(data,'$.start_ms'))<?
            ORDER BY id
        """, (SPEAKER_WINDOW, prefix, prefix[:-1] + ";", meeting["project_id"], grant["version"],
              min_start, max_end))]
        n_win = len(windows)
        if n_win == 0:
            for segment in segments:
                yield segment, _display(segment, (), gaps)
            return
        w_los = [w["gap_begin_ms"] if w.get("gap_begin_ms") is not None else w["start_ms"] for w in windows]
        w_his = [w["end_ms"] for w in windows]
        # accept_window enforces monotonic non-overlapping windows, so w_los and w_his are
        # normally already sorted. Handle arbitrary order/overlaps without losing O(N + W).
        if any(w_los[i] > w_los[i + 1] for i in range(n_win - 1)):
            order = sorted(range(n_win), key=w_los.__getitem__)
            windows = [windows[i] for i in order]
            w_los = [w_los[i] for i in order]
            w_his = [w_his[i] for i in order]
        monotonic_hi = all(w_his[i] <= w_his[i + 1] for i in range(n_win - 1))
        if monotonic_hi:
            left = 0
            for segment in segments:
                seg_start = segment["audio_start_ms"]
                seg_end = segment["audio_end_ms"]
                while left < n_win and w_his[left] <= seg_start:
                    left += 1
                right = bisect_left(w_los, seg_end, left)
                if right - left > MAX_WINDOWS_PER_PAGE:
                    yield segment, {"state": "unavailable"}
                else:
                    yield segment, _display(segment, windows[left:right], gaps)
            return
        # General sweep fallback for non-monotonic/nested synthetic window spans.
        active_heap = []
        wi = 0
        for segment in segments:
            seg_start = segment["audio_start_ms"]
            seg_end = segment["audio_end_ms"]
            while wi < n_win and w_los[wi] < seg_end:
                if w_his[wi] > seg_start:
                    heapq.heappush(active_heap, (w_his[wi], wi, w_los[wi], windows[wi]))
                wi += 1
            while active_heap and active_heap[0][0] <= seg_start:
                heapq.heappop(active_heap)
            matched = [w for _hi, _idx, lo, w in active_heap if lo < seg_end]
            if len(matched) > MAX_WINDOWS_PER_PAGE:
                yield segment, {"state": "unavailable"}
            else:
                yield segment, _display(segment, matched, gaps)

    def _owner_grant(self, db, actor, mid):
        meeting = self._meeting(db, actor, mid, "owner")
        grant = self._grant(db, meeting)
        require(grant["enabled"] and grant.get("owner_id") == actor["id"], UNAVAILABLE, 404)
        return meeting, grant

    def _edit_basis(self, db, actor, meeting, grant, refs):
        require(len({r.segment_id for r in refs}) == len(refs), "同一原话不能重复选择", 400)
        items = self._review_in(db, actor, meeting, grant, refs)["items"]
        require(items and all(row["state"] in {"anonymous", "confirmed"} for row in items),
                "所选内容包含多人、缺口或已变更原话，请刷新后单独核对", 409)
        return items

    @staticmethod
    def _stage_is_current(record, actor, meeting, grant):
        return (record and record["project_id"] == meeting["project_id"]
                and record["owner_id"] == actor["id"] and record["authorization_version"] == grant["version"])

    def preview_edit(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            meeting, grant = self._owner_grant(db, actor, mid)
            basis = self._edit_basis(db, actor, meeting, grant, change.refs)
            groups = {(i.get("manual_group") or (i["epoch"], i["source"], i["group"])) for i in basis}
            if change.action == "merge":
                require(len(groups) > 1, "合并需选择至少两个声音组", 409)
                labels = {i["display_name"] for i in basis if "display_name" in i}
                require(len(labels) <= 1, "需先解决已确认称呼冲突，再合并声音组", 409)
            if change.action == "split":
                require(len(groups) == 1, "拆分仅能选择同一声音组中的区间", 409)
            db.execute("""DELETE FROM records WHERE kind=? AND id>=? AND id<?
                          AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.expires')<=?""",
                       (SPEAKER_PREVIEW, mid + ":", mid + ";", meeting["project_id"], time.time()))
            count = db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                               (SPEAKER_PREVIEW, mid + ":", mid + ";")).fetchone()[0]
            require(count < 16, "已有待确认预览，请稍候再试", 409)
            preview_id = secrets.token_hex(16)
            record = {"project_id": meeting["project_id"], "owner_id": actor["id"], "boot": self.wb.boot_id,
                      "authorization_version": grant["version"], "expires": time.time() + PREVIEW_SECONDS,
                      "change": change.model_dump(), "basis": basis}
            self.wb.store._put(db, SPEAKER_PREVIEW, mid + ":" + preview_id, record)
            return {"preview_id": preview_id, "authorization_version": grant["version"], "items": basis,
                    "action": change.action, "display_name": change.display_name}

    def _existing_operation(self, db, actor, meeting, grant, operation_id, *, request):
        record = _get(db, SPEAKER_OP, meeting["id"] + ":" + operation_id)
        if record is None:
            count = db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                               (SPEAKER_OP, meeting["id"] + ":", meeting["id"] + ";")).fetchone()[0]
            require(count < MAX_OPERATIONS, "本场标注操作已达上限", 409)
            return None
        require(self._stage_is_current(record, actor, meeting, grant) and record["request"] == request,
                "相同操作号不能提交不同标注", 409)
        return record["result"]

    def _save_operation(self, db, actor, meeting, grant, operation_id, request, refs, prior, updates):
        result = {"operation_id": operation_id, "authorization_version": grant["version"],
                  "items": [{"segment_id": ref.segment_id, "revision": ref.revision,
                             "attribution_version": value["version"]} for ref, value in zip(refs, updates)]}
        self.wb.store._put(db, SPEAKER_OP, meeting["id"] + ":" + operation_id, {
            "project_id": meeting["project_id"], "owner_id": actor["id"], "authorization_version": grant["version"],
            "request": request, "result": result, "prior": prior,
        })
        return result

    @staticmethod
    def _acoustic_basis(item):
        return [item.get("epoch"), item.get("source"), item.get("group")]

    def _write_attribution(self, db, meeting, grant, ref, before, *, display_name, manual_group, basis):
        updated = {"project_id": meeting["project_id"], "revision": ref.revision,
                   "authorization_version": grant["version"], "version": (before or {}).get("version", 0) + 1,
                   "display_name": display_name, "manual_group": manual_group, "acoustic_basis": self._acoustic_basis(basis)}
        key = meeting["id"] + ":" + ref.segment_id
        if before and before.get("display_name"):
            same_confirmation = (before.get("revision") == ref.revision
                                 and before.get("authorization_version") == grant["version"]
                                 and before.get("acoustic_basis") == updated["acoustic_basis"]
                                 and before.get("manual_group") == manual_group and bool(display_name))
            if evidence := getattr(self.wb, "speaker_confirmed_evidence", None):
                evidence.attribution_changed(db, meeting, ref, before, updated,
                                             same_confirmation=same_confirmation)
            if not same_confirmation:
                invalidate_source(db, self.wb, meeting["project_id"], meeting["id"], ref.segment_id)
        self.wb.store._put(db, SPEAKER_LABEL, key, updated)
        return updated

    def apply_edit(self, actor, mid, application):
        with self.wb.store.transaction() as db:
            meeting, grant = self._owner_grant(db, actor, mid)
            request = {"preview_id": application.preview_id}
            hit = self._existing_operation(db, actor, meeting, grant, application.operation_id, request=request)
            if hit is not None:
                return hit
            preview = _get(db, SPEAKER_PREVIEW, mid + ":" + application.preview_id)
            require(self._stage_is_current(preview, actor, meeting, grant) and preview["boot"] == self.wb.boot_id
                    and preview["expires"] > time.time(), "预览已失效，请刷新后重试", 409)
            change = AttributionPreview.model_validate(preview["change"])
            basis = self._edit_basis(db, actor, meeting, grant, change.refs)
            require(basis == preview["basis"], "所选范围已变更，请刷新后重新预览", 409)
            before = [self._label(db, meeting, ref) for ref in change.refs]
            group = "m" + secrets.token_hex(8) if change.action in {"split", "merge"} else None
            updates = []
            for ref, prior, item in zip(change.refs, before, basis):
                display_name = item.get("display_name")
                if change.action == "label":
                    display_name = change.display_name
                elif change.action == "clear":
                    display_name = None
                applied_group = group or item.get("manual_group")
                updates.append(self._write_attribution(db, meeting, grant, ref, prior,
                                                       display_name=display_name, manual_group=applied_group, basis=item))
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (SPEAKER_PREVIEW, mid + ":" + application.preview_id))
            return self._save_operation(db, actor, meeting, grant, application.operation_id, request,
                                        change.refs, before, updates)

    def undo_edit(self, actor, mid, operation):
        with self.wb.store.transaction() as db:
            meeting, grant = self._owner_grant(db, actor, mid)
            request = {"undo_operation": operation.previous_operation_id}
            hit = self._existing_operation(db, actor, meeting, grant, operation.operation_id, request=request)
            if hit is not None:
                return hit
            prior = _get(db, SPEAKER_OP, mid + ":" + operation.previous_operation_id)
            require(self._stage_is_current(prior, actor, meeting, grant), "标注操作已过期，无法撤销", 409)
            receipts = prior["result"]["items"]
            refs = [AttributionReference(segment_id=item["segment_id"], revision=item["revision"]) for item in receipts]
            basis = self._edit_basis(db, actor, meeting, grant, refs)
            require(all(a["attribution_version"] == b["attribution_version"] for a, b in zip(basis, receipts)),
                    "所选原话已有后续标注，不能覆盖更新", 409)
            current = [self._label(db, meeting, ref) for ref in refs]
            updates = []
            for ref, old, row, item in zip(refs, prior["prior"], current, basis):
                old = old or {}
                # Only restore a label from this exact still-authorized source.
                old_is_current = (old.get("revision") == ref.revision and old.get("authorization_version") == grant["version"]
                                  and old.get("acoustic_basis") == self._acoustic_basis(item))
                updates.append(self._write_attribution(db, meeting, grant, ref, row,
                    display_name=old.get("display_name") if old_is_current else None,
                    manual_group=old.get("manual_group") if old_is_current else None, basis=item))
            return self._save_operation(db, actor, meeting, grant, operation.operation_id, request, refs, current, updates)


def _display(segment, windows, gaps):
    start, end = segment["audio_start_ms"], segment["audio_end_ms"]
    for gap in gaps:
        if gap.get("source") not in {None, segment["source"]}:
            continue
        left, right = gap.get("start_ms"), gap.get("end_ms")
        if type(left) is not int or type(right) is not int or (left < end and start < right):
            return {"state": "unresolved"}
    unreliable = False
    groups, analyzed = set(), []
    for window in windows:
        if window["stream_id"] != segment["stream_id"]:
            continue
        if "gap_begin_ms" in window and window["gap_begin_ms"] < end and start < window["gap_end_ms"]:
            unreliable = True
        for part in window["intervals"]:
            left, right = max(part["start_ms"], start), min(part["end_ms"], end)
            if left >= right:
                continue
            quality = part["quality"]
            if quality == "overlap":
                return {"state": "multiple"}
            if quality not in {"speech","silence"}:
                unreliable = True
                continue
            if quality == "speech":
                groups.add(part["anonymous_group"])
            analyzed.append((left,right,quality))
    # Credible turn-taking excludes a whole-utterance name even if it occupies
    # only the final fraction; an unknown or unreceived tail isn't silence.
    if len(groups) > 1:
        return {"state": "multiple"}
    if unreliable:
        return {"state": "unresolved"}
    seen_until = start
    by_quality = {"speech":start,"silence":start}
    awaiting = False
    for left,right,quality in sorted(analyzed):
        other = "silence" if quality=="speech" else "speech"
        if by_quality[other] > left:
            return {"state": "unresolved"}  # conflicting analyzed time
        awaiting |= left > seen_until
        seen_until = max(seen_until,right)
        by_quality[quality] = max(by_quality[quality],right)
    if awaiting or seen_until < end:
        return {"state": "unresolved","basis_state":"awaiting_coverage"}
    # Only verified silence is excluded from the voiced denominator. With no
    # unresolved evidence and exactly one group, all effective speech belongs
    # to that group; silence alone cannot establish a speaker.
    if len(groups) == 1:
        return {"state": "anonymous", "group": next(iter(groups))}
    return {"state": "unresolved"}


def register_speaker_attribution(app, wb, body):
    # This enables only known synthetic fixtures. Real users cannot activate
    # an unmeasured model through backend configuration or a generic ASR token.
    experimental = bool(app.config.get("TESTING") and app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST"))
    service = SpeakerAttribution(wb, experimental=experimental)
    if not experimental:
        return
    install_speaker_restore_fence(wb.store,
        authority_root=app.config.get("WORKBENCH_SPEAKER_AUTHORITY_ROOT"),
        backup_root=app.config.get("WORKBENCH_SPEAKER_BACKUP_ROOT"))
    app.extensions["speaker_attribution_synthetic"] = service
    wb.speaker_attribution = service
    from live.speaker_confirmed_evidence import register_speaker_confirmed_evidence
    from live.speaker_named_reading import NamedReadingRequest, NamedReadingView, SpeakerNamedReading
    from live.speaker_profiles import register_speaker_profiles

    named = wb.speaker_named_reading = SpeakerNamedReading(
        service, managed_root=app.config.get("WORKBENCH_SPEAKER_READING_ROOT"),
        backup_root=app.config.get("WORKBENCH_SPEAKER_BACKUP_ROOT"),
        authority_root=app.config.get("WORKBENCH_SPEAKER_AUTHORITY_ROOT"))
    vault_token = app.config.get("WORKBENCH_SPEAKER_VAULT_TEST_TOKEN", "")
    profiles = register_speaker_profiles(app, service, body, vault_token)
    if app.config.get("WORKBENCH_SPEAKER_MATCH_QA_TEST"):
        from live.speaker_match_qa import register_speaker_match_qa

        register_speaker_match_qa(app, profiles, body, vault_token)
        if app.config.get("WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST"):
            from live.speaker_live_match_qa import register_speaker_live_match_qa

            register_speaker_live_match_qa(app, profiles, body, vault_token)
    register_speaker_confirmed_evidence(app, service, body)
    from live.speaker_audit_binding import SpeakerAuditBinding
    from live.speaker_view_status import register_speaker_view_status

    register_speaker_view_status(app, wb)
    wb.speaker_audit_binding = SpeakerAuditBinding(wb.speaker_confirmed_evidence)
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
        result = service.configure(g.member, mid, body(AttributionPermission))
        named.sweep(mid)
        profiles.sweep(mid)
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/view")
    def speaker_attribution_view(mid):
        local("owner")
        return jsonify(service.review(g.member, mid, body(AttributionReview))), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/preview")
    def speaker_attribution_preview(mid):
        local("owner")
        return jsonify(service.preview_edit(g.member, mid, body(AttributionPreview))), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/apply")
    def speaker_attribution_apply(mid):
        local("owner")
        result = service.apply_edit(g.member, mid, body(AttributionApply))
        named.sweep(mid)
        profiles.sweep(mid)
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/undo")
    def speaker_attribution_undo(mid):
        local("owner")
        result = service.undo_edit(g.member, mid, body(AttributionUndo))
        named.sweep(mid)
        profiles.sweep(mid)
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.get("/live/v2/meetings/<mid>/speaker-attribution/named-reading")
    def speaker_named_status(mid):
        local("owner")
        return jsonify(named.status(g.member, mid)), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/named-reading")
    def speaker_named_generate(mid):
        local("owner")
        return jsonify(named.generate(g.member, mid, body(NamedReadingRequest))), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-attribution/named-reading/read")
    def speaker_named_read(mid):
        local("owner")
        return jsonify(named.read_current(g.member,mid,body(NamedReadingView))), 200, {"Cache-Control": "no-store"}

    @app.post("/internal/live/v2/meetings/<mid>/speaker-attribution/session")
    def speaker_attribution_session(mid):
        native()
        return jsonify(service.open_session(g.member, mid, body(NativeAttributionScope)))

    @app.post("/internal/live/v2/meetings/<mid>/speaker-attribution/window")
    def speaker_attribution_window(mid):
        native()
        return jsonify(service.accept_window(g.member, mid, body(NativeAttributionWindow)))
