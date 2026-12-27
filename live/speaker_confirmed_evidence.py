"""Opt-in, synthetic-only local evidence for explicitly linked people.

This is not the generic ask/model or summary pipeline. It does not accept a free
form question, infer who is responsible, generate tasks, write a named file or
send anything to a provider. It keeps no read cache, raw quotes or display-name
copies; every response reopens the same SQLite evidence and authorization.
"""
from hashlib import sha256
import json
import re
import secrets
import time
import unicodedata
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, model_validator

from live.contracts import Contract
from live.speaker_attribution import AttributionReference, LOCAL_CLIENTS, SPEAKER_LABEL, UNAVAILABLE, _get
from live.speaker_profiles import OPAQUE, PROFILE
from live.store import (
    LiveError,
    WB_SPK_EV_HIST_ACTIVE_WHERE,
    WB_SPK_EV_LINK_PERSON_WHERE,
    require,
)
from live.speaker_restore_fence import require_current_speaker_state
from live.speaker_subject_binding import bind_person, invalidate_source

PERSON = "wb_speaker_evidence_person"
LINK = "wb_speaker_evidence_link"
HISTORY = "wb_speaker_evidence_history"
HISTORY_PURPOSE = "local_historical_evidence"
EVIDENCE_PAGE_SIZE = 120
MAX_PERIOD = 90 * 86400
Classification = Literal["quote_only", "first_person_commitment", "delegation", "reported_speech"]
_NO_EVIDENCE = {"state": "no_evidence", "message": "未找到可用的已确认发言"}


class EvidenceLink(Contract):
    reference: AttributionReference
    expected_attribution_version: int = Field(ge=1)
    expected_authorization_version: int = Field(ge=1)
    expected_link_version: int = Field(default=0, ge=0)
    person_id: str | None = Field(default=None, pattern=OPAQUE)
    create_person: bool = False
    # Selecting a voice profile is a separate, optional manual association.
    profile_id: str | None = Field(default=None, pattern=OPAQUE)
    classification: Classification = "quote_only"
    confirmed: Literal[True]

    @model_validator(mode="after")
    def selected(self):
        if self.create_person == bool(self.person_id) or (self.profile_id and not self.create_person):
            raise ValueError("explicitly select one existing or new person")
        return self


class EvidenceMinutesReference(AttributionReference):
    expected_attribution_version: int = Field(ge=1)
    expected_authorization_version: int = Field(ge=1)
    expected_link_version: int = Field(ge=1)


class EvidenceHistory(Contract):
    person_id: str = Field(pattern=OPAQUE)
    expected_version: int = Field(ge=0)
    enabled: bool
    expires_at: int = Field(default=0, ge=0)
    refs: list[EvidenceMinutesReference] = Field(default_factory=list, max_length=EVIDENCE_PAGE_SIZE)
    confirmed: Literal[True]

    @model_validator(mode="after")
    def expiration(self):
        if self.enabled != bool(self.expires_at) or self.enabled != bool(self.refs):
            raise ValueError("a historical permission must have a selected scope and expiry")
        return self


class EvidenceForget(Contract):
    expected_version: int = Field(ge=1)
    confirmed: Literal[True]


class EvidenceLookup(Contract):
    person_id: str | None = Field(default=None, pattern=OPAQUE)
    exact_name: str | None = Field(default=None, min_length=1, max_length=40)
    history_meeting_ids: list[str] = Field(default_factory=list, max_length=12)
    contains: str | None = Field(default=None, min_length=1, max_length=96)
    cursor: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,8}:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def selector(self):
        if bool(self.person_id) == bool(self.exact_name):
            raise ValueError("select a person or one exact label")
        values = self.history_meeting_ids
        if len(set(values)) != len(values) or any(not 0 < len(mid) <= 100 for mid in values):
            raise ValueError("invalid history scope")
        return self


class EvidenceUnlink(Contract):
    segment_id: str = Field(min_length=1, max_length=240)
    expected_link_version: int = Field(ge=1)
    confirmed: Literal[True]


class EvidenceMinutes(Contract):
    include_confirmed_quotes: Literal[True]
    refs: list[EvidenceMinutesReference] = Field(min_length=1, max_length=EVIDENCE_PAGE_SIZE)


def _require_exact_selection(refs, rows):
    expected = {(ref.segment_id, ref.revision): (ref.expected_authorization_version,
                ref.expected_attribution_version, ref.expected_link_version) for ref in refs}
    current = {(row["reference"]["segment_id"], row["reference"]["revision"]):
               (row["authorization_version"], row["attribution_version"], row["link_version"]) for row in rows}
    require(len({ref.segment_id for ref in refs}) == len(refs), "同一原话不能重复选择", 400)
    require(expected == current, "所选署名已更正、撤回或不可验证，请重新选择", 409)


def _fold(value):
    return unicodedata.normalize("NFKC", value.strip()).casefold()


def _quote_signature(row):
    # Catch stale plaintext changes even if a restore accidentally reused a revision.
    snapshot = [row[k] for k in ("segment_id", "revision", "capture_epoch", "source",
                                "audio_start_ms", "audio_end_ms", "text")]
    return sha256(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _meeting_range(mid):
    return mid + ":", mid + ";"


def remove_meeting_confirmed_evidence(db, mid, project):
    """Run in the existing deletion fence, before attempting disk deletion."""
    lower, upper = _meeting_range(mid)
    db.execute("""DELETE FROM records WHERE kind IN (?, ?) AND id>=? AND id<?
                  AND json_extract(data,'$.project_id')=?""", (LINK, HISTORY, lower, upper, project))


def retire_meeting_confirmed_links(db, wb, mid, project):
    """Reconfiguration is not permission to keep or reactivate old evidence."""
    lower, upper = _meeting_range(mid)
    for key, data in db.execute("""SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?
            AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.active')=1""",
            (LINK, lower, upper, project)).fetchall():
        row = json.loads(data)
        tombstone = {field: row[field] for field in ("meeting_id", "owner_id", "project_id")}
        wb.store._put(db, LINK, key, {**tombstone, "version": row["version"] + 1, "active": False})
    for key, data in db.execute("""SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?
            AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.enabled')=1""",
            (HISTORY, lower, upper, project)).fetchall():
        row = json.loads(data)
        row.update(version=row["version"]+1, enabled=False, expires_at=0, allowed={})
        wb.store._put(db, HISTORY, key, row)


class SpeakerConfirmedEvidence:
    def __init__(self, speaker, now=time.time):
        self.speaker = speaker
        self.wb = speaker.wb
        self.now = now

    @staticmethod
    def _owned(row, actor, project):
        return row and row["owner_id"] == actor["id"] and row["project_id"] == project

    def _person(self, db, actor, project, pid):
        row = _get(db, PERSON, pid)
        return row if self._owned(row, actor, project) and row["state"] == "active" else None

    def _confirmed(self, db, actor, meeting, grant, refs, *, prefetched_segments=None):
        if not refs:
            return {}
        if prefetched_segments is not None:
            rows = self.speaker._review_in(
                db, actor, meeting, grant, refs, prefetched_segments=prefetched_segments
            )["items"]
        else:
            rows = self.speaker._review_in(db, actor, meeting, grant, refs)["items"]
        return {(row["segment_id"], row["revision"]): row for row in rows if row["state"] == "confirmed"}

    def link(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            meeting, grant = self.speaker._owner_grant(db, actor, mid)
            project, ref = meeting["project_id"], change.reference
            require(grant["version"] == change.expected_authorization_version, "本场授权已更新，请重新确认", 409)
            confirmed = self._confirmed(db, actor, meeting, grant, [ref]).get((ref.segment_id, ref.revision))
            require(confirmed and confirmed["attribution_version"] == change.expected_attribution_version,
                    "请先核对并人工确认当前原话的发言归属", 409)
            key = mid + ":" + ref.segment_id
            old = _get(db, LINK, key)
            if old:
                require(self._owned(old, actor, project), UNAVAILABLE, 404)
            require(change.expected_link_version == (old["version"] if old else 0), "人物关联已更新", 409)
            if change.create_person:
                pid = secrets.token_hex(16)
                if change.profile_id:
                    profile = _get(db, PROFILE, change.profile_id)
                    require(self._owned(profile, actor, project) and profile["state"] != "forgotten", UNAVAILABLE, 404)
                    # A single optional voice-profile mapping for a person, and no
                    # linkage inferred from a sample's name or source occurrence.
                    exists = db.execute("""SELECT 1 FROM records WHERE kind=?
                        AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                        AND json_extract(data,'$.profile_id')=? AND json_extract(data,'$.state')='active'
                        LIMIT 1""", (PERSON, project, actor["id"], change.profile_id)).fetchone()
                    require(not exists, "该档案已由人工关联，请选择现有人物", 409)
                self.wb.store._put(db, PERSON, pid, {"owner_id": actor["id"], "project_id": project,
                                    "state": "active", "version": 1, "profile_id": change.profile_id})
            else:
                pid = change.person_id
                require(self._person(db, actor, project, pid), UNAVAILABLE, 404)
            person = self._person(db, actor, project, pid)
            require(person, UNAVAILABLE, 404)
            bind_person(db, self.wb, {**actor, "project_id": project}, mid, ref.segment_id, pid, person.get("profile_id"))
            raw = _get(db, "wb_segment", key)
            require(raw and raw.get("text", "").strip(), "这段没有可用原话", 409)
            version = change.expected_link_version + 1
            row = {"meeting_id": mid, "owner_id": actor["id"], "project_id": project,
                   "person_id": pid, **ref.model_dump(), "attribution_version": confirmed["attribution_version"],
                   "authorization_version": grant["version"], "source_signature": _quote_signature(raw),
                   "classification": change.classification, "version": version, "active": True}
            self.wb.store._put(db, LINK, key, row)
            return {"state": "linked", "person_id": pid, "link_version": version}

    def unlink(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            meeting = self.speaker._meeting(db, actor, mid, "owner")
            key = mid + ":" + change.segment_id
            row = _get(db, LINK, key)
            require(self._owned(row, actor, meeting["project_id"]), UNAVAILABLE, 404)
            require(row["active"] and row["version"] == change.expected_link_version, "人物关联已更新", 409)
            self._retire_link(db, key, row)
            invalidate_source(db, self.wb, meeting["project_id"], mid, change.segment_id)
            return {"state": "withdrawn", "link_version": row["version"] + 1}

    def _retire_link(self, db, key, row):
        tombstone = {field: row[field] for field in ("meeting_id", "owner_id", "project_id")}
        self.wb.store._put(db, LINK, key, {**tombstone, "version": row["version"] + 1, "active": False})

    def attribution_changed(self, db, meeting, ref, before, updated, *, same_confirmation):
        key = meeting["id"] + ":" + ref.segment_id
        row = _get(db, LINK, key)
        if not row or not row.get("active") or row["project_id"] != meeting["project_id"]:
            return
        raw = _get(db, "wb_segment", key)
        if (same_confirmation and row["attribution_version"] == before["version"]
                and row["revision"] == ref.revision and row["authorization_version"] == updated["authorization_version"]
                and raw and _quote_signature(raw) == row["source_signature"]):
            # Display-only edit. Keep the same identity and historically
            # approved exact quote; old UI confirmations still see a new
            # attribution version and cannot submit a stale write.
            row["attribution_version"] = updated["version"]
            self.wb.store._put(db, LINK, key, row)
        else:
            self._retire_link(db, key, row)

    def named_subject(self, db, actor, meeting, current, raw):
        """File manifest only: user rendering must never contain these IDs."""
        link = _get(db, LINK, meeting["id"] + ":" + current["segment_id"])
        return self._named_subject_for_link(db, actor, meeting["project_id"], current, raw, link, {})

    def _named_subject_for_link(self, db, actor, project, current, raw, link, person_cache):
        if (not self._owned(link, actor, project) or not link.get("active")
                or link["revision"] != current["revision"]
                or link["attribution_version"] != current["attribution_version"]
                or link["authorization_version"] != current["authorization_version"]
                or link["source_signature"] != _quote_signature(raw)):
            return None
        pid = link["person_id"]
        if pid not in person_cache:
            person_cache[pid] = self._person(db, actor, project, pid)
        person = person_cache[pid]
        return (pid, person["version"], link["version"]) if person else None

    def named_subjects_batch(self, db, actor, meeting, confirmed_rows):
        """Batch equivalent of named_subject() for SpeakerNamedReading._snapshot()."""
        if not confirmed_rows:
            return {}
        mid = meeting["id"]
        project = meeting["project_id"]
        lower, upper = _meeting_range(mid)
        links = {
            lid: json.loads(lraw)
            for lid, lraw in db.execute(
                "SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?",
                (LINK, lower, upper),
            )
        }
        if not links:
            return {}
        person_cache = {}
        out = {}
        for current, raw in confirmed_rows:
            sid = current["segment_id"]
            link = links.get(mid + ":" + sid)
            subject = self._named_subject_for_link(db, actor, project, current, raw, link, person_cache)
            if subject:
                out[sid] = subject
        return out

    def history(self, actor, mid, change):
        with self.wb.store.transaction() as db:
            # Revocation need not read prior utterances or a live acoustic grant.
            meeting = self.speaker._meeting(db, actor, mid, "owner")
            project = meeting["project_id"]
            require(self._person(db, actor, project, change.person_id), UNAVAILABLE, 404)
            key = mid + ":" + change.person_id
            old = _get(db, HISTORY, key)
            require(not old or self._owned(old, actor, project), UNAVAILABLE, 404)
            require(change.expected_version == (old["version"] if old else 0), "历史原话授权已更新", 409)
            if change.enabled:
                _, grant = self.speaker._owner_grant(db, actor, mid)
                current_time = self.now()
                require(meeting["state"] == "ended" and current_time < change.expires_at <= current_time + MAX_PERIOD,
                        "只能在已结束的会议中明确选择历史原话的用途和有效期", 409)
                rows = self._rows(db, actor, meeting, grant, person_id=change.person_id, refs=change.refs)
                _require_exact_selection(change.refs, rows)
                # Freeze precisely the current eligible selections. New/edited
                # links (including later revisions) require explicit reapproval.
                allowed = {row["reference"]["segment_id"]: row["link_version"] for row in rows}
            else:
                grant, allowed = {"version": 0}, {}
            version = change.expected_version + 1
            self.wb.store._put(db, HISTORY, key, {"owner_id": actor["id"], "project_id": project,
                "meeting_id": mid, "person_id": change.person_id, "purpose": HISTORY_PURPOSE,
                "enabled": change.enabled, "version": version, "expires_at": change.expires_at,
                "authorization_version": grant["version"], "allowed": allowed})
            return {"state": "allowed" if change.enabled else "withdrawn", "version": version}

    def forget(self, actor, pid, change):
        with self.wb.store.transaction() as db:
            require_current_speaker_state(self.wb.store, db)
            owner = _get(db, "member", actor["id"])
            require(self.speaker.experimental and owner and owner.get("enabled") and owner.get("role") == "owner",
                    UNAVAILABLE, 404)
            person = self._person(db, owner, owner["project_id"], pid)
            require(person, UNAVAILABLE, 404)
            require(person["version"] == change.expected_version, "人物已更新", 409)
            person.update(state="removed", version=person["version"] + 1, profile_id=None)
            self.wb.store._put(db, PERSON, pid, person)
            keys = owner["project_id"], owner["id"], pid
            for key, raw in list(db.execute(
                f"""SELECT id,data FROM records WHERE {WB_SPK_EV_LINK_PERSON_WHERE}
                    AND kind='wb_speaker_evidence_link'
                    AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                    AND json_extract(data,'$.person_id')=?""",
                keys,
            )):
                linked = json.loads(raw)
                self._retire_link(db, key, linked)
                invalidate_source(db, self.wb, owner["project_id"], linked["meeting_id"], linked["segment_id"])
            db.execute(
                f"""DELETE FROM records WHERE {WB_SPK_EV_LINK_PERSON_WHERE}
                    AND kind='wb_speaker_evidence_history'
                    AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                    AND json_extract(data,'$.person_id')=?""",
                keys,
            )
            return {"state": "removed", "version": person["version"]}

    def _historically_approved(self, db, actor, meeting, grant, linked):
        if meeting["state"] != "ended":
            return False
        permission = _get(db, HISTORY, meeting["id"] + ":" + linked["person_id"])
        require_current_speaker_state(self.wb.store, db)
        return bool(self._owned(permission, actor, meeting["project_id"]) and permission["enabled"]
                    and permission["expires_at"] > self.now()
                    and permission["purpose"] == HISTORY_PURPOSE
                    and permission["authorization_version"] == grant["version"]
                    and permission["allowed"].get(linked["segment_id"]) == linked["version"])

    def _link_batches(self, db, actor, meeting, grant, *, person_id, refs, segment_ids=None):
        """Bound each SQL read, not the lifetime number of links in a meeting."""
        lower, upper = _meeting_range(meeting["id"])
        if person_id is not None:
            criteria = (lower, upper, meeting["project_id"], actor["id"], grant["version"], person_id)
            sql = f"""SELECT id,data FROM records WHERE {WB_SPK_EV_LINK_PERSON_WHERE}
                AND kind='wb_speaker_evidence_link' AND id>=? AND id<?
                AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                AND json_extract(data,'$.authorization_version')=? AND json_extract(data,'$.active')=1
                AND json_extract(data,'$.person_id')=?"""
        else:
            criteria = (LINK, lower, upper, meeting["project_id"], actor["id"], grant["version"])
            sql = """SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?
                AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                AND json_extract(data,'$.authorization_version')=? AND json_extract(data,'$.active')=1"""
        if refs is not None:
            keys = [meeting["id"] + ":" + ref.segment_id for ref in refs]
            if keys:
                specific = " AND id IN (" + ",".join("?" for _ in keys) + ")"
                yield [json.loads(row[1]) for row in db.execute(sql + specific, (*criteria, *keys))]
            return
        if segment_ids is not None:
            sorted_keys = [meeting["id"] + ":" + sid for sid in sorted(segment_ids)]
            for i in range(0, len(sorted_keys), EVIDENCE_PAGE_SIZE):
                chunk = sorted_keys[i : i + EVIDENCE_PAGE_SIZE]
                specific = " AND id IN (" + ",".join("?" for _ in chunk) + ")"
                rows = [json.loads(row[1]) for row in db.execute(sql + specific, (*criteria, *chunk))]
                if rows:
                    yield rows
            return
        cursor = lower
        while True:
            batch = db.execute(sql + " AND id>? ORDER BY id LIMIT ?",
                               (*criteria, cursor, EVIDENCE_PAGE_SIZE)).fetchall()
            if not batch:
                return
            yield [json.loads(row[1]) for row in batch]
            if len(batch) < EVIDENCE_PAGE_SIZE:
                return
            cursor = batch[-1][0]

    def _rows(self, db, actor, meeting, grant, *, person_id=None, history=False, refs=None, exact_name=None):
        mid, project = meeting["id"], meeting["project_id"]
        if history:
            if meeting["state"] != "ended":
                return []
            require_current_speaker_state(self.wb.store, db)
        segment_ids = None
        if exact_name is not None and refs is None:
            lower, upper = _meeting_range(mid)
            target_name = _fold(exact_name)
            matching_sids = set()
            for lid, lraw in db.execute(
                """SELECT id,data FROM records
                   WHERE kind=? AND id>=? AND id<?
                     AND json_extract(data,'$.project_id')=?
                     AND json_extract(data,'$.authorization_version')=?
                     AND json_extract(data,'$.display_name') IS NOT NULL""",
                (SPEAKER_LABEL, lower, upper, project, grant["version"]),
            ):
                lrow = json.loads(lraw)
                dname = lrow.get("display_name")
                if isinstance(dname, str) and _fold(dname) == target_name:
                    matching_sids.add(lid[len(lower):])
            if not matching_sids:
                return []
            segment_ids = matching_sids
        selected = {(ref.segment_id, ref.revision) for ref in refs} if refs is not None else None
        output, people, history_perms = [], {}, {}
        for batch in self._link_batches(db, actor, meeting, grant, person_id=person_id, refs=refs, segment_ids=segment_ids):
            allowed = []
            for link in batch:
                if link["meeting_id"] != mid:
                    continue
                if selected is not None and (link["segment_id"], link["revision"]) not in selected:
                    continue
                pid = link["person_id"]
                if history:
                    if pid not in history_perms:
                        history_perms[pid] = _get(db, HISTORY, mid + ":" + pid)
                    perm = history_perms[pid]
                    if not (
                        self._owned(perm, actor, project)
                        and perm["enabled"]
                        and perm["expires_at"] > self.now()
                        and perm["purpose"] == HISTORY_PURPOSE
                        and perm["authorization_version"] == grant["version"]
                        and perm["allowed"].get(link["segment_id"]) == link["version"]
                    ):
                        continue
                if pid not in people:
                    people[pid] = self._person(db, actor, project, pid)
                if people[pid]:
                    allowed.append(link)
            if not allowed:
                continue
            requested = [AttributionReference(segment_id=row["segment_id"], revision=row["revision"]) for row in allowed]
            seg_keys = tuple(dict.fromkeys(mid + ":" + ref.segment_id for ref in requested))
            segments = {}
            for i in range(0, len(seg_keys), 500):
                chunk = seg_keys[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for skey, sraw in db.execute(
                    f"SELECT id,data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                    chunk,
                ):
                    segments[skey] = json.loads(sraw)
            confirmed = self._confirmed(db, actor, meeting, grant, requested, prefetched_segments=segments)
            for link, ref in zip(allowed, requested):
                current = confirmed.get((ref.segment_id, ref.revision))
                if not current or current["attribution_version"] != link["attribution_version"]:
                    continue
                raw = segments.get(mid + ":" + ref.segment_id)
                if not raw or _quote_signature(raw) != link["source_signature"]:
                    continue
                output.append({"person_id": link["person_id"], "display_name": current["display_name"],
                               "meeting_id": mid, "reference": ref.model_dump(),
                               "authorization_version": grant["version"],
                               "attribution_version": current["attribution_version"], "link_version": link["version"],
                               "source": current["source"], "capture_epoch": current["epoch"],
                               "start_ms": raw["audio_start_ms"], "end_ms": raw["audio_end_ms"], "quote": raw["text"],
                               "classification": link["classification"], "_order": raw.get("transcript_order", raw["event_seq"])})
        output.sort(key=lambda item: (item["_order"], item["reference"]["segment_id"]))
        for item in output:
            del item["_order"]
        return output

    def _lookup_page(self, actor, mid, request, rows, version_source):
        # The cursor is only a position in an authorized read, never authority.
        # Re-evaluate every read; if its scope, revisions, identity or membership
        # projection changed, force a fresh first page rather than mixing views.
        selector = request.model_dump(exclude={"cursor"})
        versions = ([row["meeting_id"], row["reference"], row["person_id"], row["authorization_version"],
                     row["attribution_version"], row["link_version"]] for row in version_source)
        snapshot = sha256(json.dumps([self.wb.boot_id, actor["id"], actor["project_id"], mid, selector,
                                      list(versions)], separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        first = 0
        if request.cursor:
            position, prior = request.cursor.split(":", 1)
            first = int(position)
            require(prior == snapshot and first < len(rows) and first % EVIDENCE_PAGE_SIZE == 0,
                    "当前范围或原话已更新，请重新查找", 409)
        next_page = first + EVIDENCE_PAGE_SIZE
        return rows[first:next_page], f"{next_page}:{snapshot}" if next_page < len(rows) else None

    def history_status(self,actor,mid,person_id):
        with self.wb.store.read_transaction() as db:
            meeting=self.speaker._meeting(db,actor,mid,"owner")
            require(self._person(db,actor,meeting["project_id"],person_id),UNAVAILABLE,404)
            row=_get(db,HISTORY,mid+":"+person_id)
            require(not row or self._owned(row,actor,meeting["project_id"]),UNAVAILABLE,404)
            result={"person_id":person_id,"version":row["version"] if row else 0,"scope":"off","expires_at":0}
            if not row or not row["enabled"]:
                return result
            result["expires_at"]=row["expires_at"]
            if row["expires_at"]<=self.now():
                return {**result,"scope":"expired"}
            try:
                _,grant=self.speaker._owner_grant(db,actor,mid)
                current={item["reference"]["segment_id"]:item["link_version"]
                         for item in self._rows(db,actor,meeting,grant,person_id=person_id,history=True)}
            except LiveError:
                current={}
            return {**result,"scope":"allowed" if current==row["allowed"] else "stale"}

    def history_candidate_ids(self, db, actor):
        require_current_speaker_state(self.wb.store, db)
        scopes = db.execute(
            f"""SELECT DISTINCT json_extract(data,'$.meeting_id') FROM records
                WHERE {WB_SPK_EV_HIST_ACTIVE_WHERE}
                  AND json_extract(data,'$.project_id')=?
                  AND json_extract(data,'$.owner_id')=?
                  AND json_extract(data,'$.purpose')=?
                  AND json_extract(data,'$.expires_at')>?
                ORDER BY 1 LIMIT 13""",
            (actor["project_id"], actor["id"], HISTORY_PURPOSE, self.now()),
        ).fetchall()
        return None if len(scopes) > 12 else [row[0] for row in scopes if row[0]]

    def write_link_versions(self,db,actor,meeting,items):
        for item in items:
            if item["state"]!="confirmed":
                continue
            row=_get(db,LINK,meeting["id"]+":"+item["segment_id"])
            if row is None:
                item["evidence_link_version"]=0
            elif self._owned(row,actor,meeting["project_id"]):
                item["evidence_link_version"]=row["version"]

    def lookup(self, actor, mid, value):
        # No external I/O occurs in this bounded SQLite transaction. Using an
        # immediate transaction serializes projection with concurrent changes.
        with self.wb.store.transaction() as db:
            meeting, grant = self.speaker._owner_grant(db, actor, mid)
            rows = self._rows(db, actor, meeting, grant, person_id=value.person_id, exact_name=value.exact_name)
            for historical in value.history_meeting_ids:
                if historical == mid:
                    continue
                try:
                    source, allowed = self.speaker._owner_grant(db, actor, historical)
                except LiveError:
                    continue                    # no identifier/title or refusal detail
                rows.extend(self._rows(db, actor, source, allowed, person_id=value.person_id, history=True, exact_name=value.exact_name))
            if value.exact_name:
                name = _fold(value.exact_name)
                matching = [row for row in rows if _fold(row["display_name"]) == name]
                people = {row["person_id"]: row for row in matching}
                if not people:
                    require(not value.cursor, "当前范围或原话已更新，请重新查找", 409)
                    return dict(_NO_EVIDENCE)
                if len(people) != 1:
                    # Resolve before using a content filter. Only visible evidence
                    # is offered as an anchor; no text or historical titles.
                    projected = [{key: row[key] for key in ("person_id", "display_name", "meeting_id", "reference")}
                                 for row in people.values()]
                    choices, cursor = self._lookup_page(actor, mid, value, projected, matching)
                    return {"state": "choose_person", "choices": choices, "next_cursor": cursor}
                rows = matching
            if value.contains:
                term = _fold(value.contains)
                rows = [row for row in rows if term and term in _fold(row["quote"])]
            if not rows:
                require(not value.cursor, "当前范围或原话已更新，请重新查找", 409)
                return dict(_NO_EVIDENCE)
            quotes, cursor = self._lookup_page(actor, mid, value, rows, rows)
            return {"state": "confirmed_quotes", "quotes": quotes, "next_cursor": cursor,
                    "note": "仅列出人工关联的原话。分类为人工确认，不代表已确认责任人、任务或截止日期。"
                            + ("仅显示本页，可继续查看。" if cursor else "")}

    def minutes(self, actor, mid, value):
        """Return a local opt-in quote appendix, never mutate/publish default minutes."""
        with self.wb.store.transaction() as db:
            meeting, grant = self.speaker._owner_grant(db, actor, mid)
            require(meeting["state"] == "ended", "请先结束会议", 409)
            rows = self._rows(db, actor, meeting, grant, refs=value.refs)
            # All-or-nothing. Delayed/stale requests must not render new names.
            _require_exact_selection(value.refs, rows)
            return {"state": "local_named_quote_appendix", "quotes": rows,
                    "note": "仅供本机核对。列出原话与人工确认署名；不生成责任、截止日期或外发纪要。"}


def register_speaker_confirmed_evidence(app, speaker, body):
    """Independent App-integration hook; never register this in ordinary builds."""
    if not (speaker.experimental and app.config.get("TESTING") and
            app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST")):
        return
    service = speaker.wb.speaker_confirmed_evidence = SpeakerConfirmedEvidence(speaker)
    app.extensions["speaker_confirmed_evidence_synthetic"] = service

    def respond(handler, contract, path_id, *, cleanup=False):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", UNAVAILABLE, 404)
        result = handler(g.member, path_id, body(contract))
        if cleanup and (named := getattr(speaker.wb, "speaker_named_reading", None)):
            named.sweep(None if contract is EvidenceForget else path_id)
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-evidence/link")
    def speaker_confirmed_link(mid):
        return respond(service.link, EvidenceLink, mid, cleanup=True)

    @app.post("/live/v2/meetings/<mid>/speaker-evidence/unlink")
    def speaker_confirmed_unlink(mid):
        return respond(service.unlink, EvidenceUnlink, mid, cleanup=True)

    @app.get("/live/v2/meetings/<mid>/speaker-evidence/history-permission")
    def speaker_confirmed_history_status(mid):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"]=="owner",UNAVAILABLE,404)
        person_id=request.args.get("person_id","")
        require(re.fullmatch(OPAQUE,person_id),UNAVAILABLE,404)
        return jsonify(service.history_status(g.member,mid,person_id)),200,{"Cache-Control":"no-store"}

    @app.post("/live/v2/meetings/<mid>/speaker-evidence/history-permission")
    def speaker_confirmed_history(mid):
        return respond(service.history, EvidenceHistory, mid)

    @app.post("/live/v2/meetings/<mid>/speaker-evidence/lookup")
    def speaker_confirmed_lookup(mid):
        return respond(service.lookup, EvidenceLookup, mid)

    @app.post("/live/v2/meetings/<mid>/speaker-evidence/minutes")
    def speaker_confirmed_minutes(mid):
        return respond(service.minutes, EvidenceMinutes, mid)

    @app.post("/live/v2/speaker-evidence/people/<pid>/forget")
    def speaker_confirmed_forget(pid):
        return respond(service.forget, EvidenceForget, pid, cleanup=True)
