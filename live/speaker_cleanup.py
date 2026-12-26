"""Local owner-only revocation independent of the experimental speech pipeline.

This surface never enrolls, identifies, exports or reads a voice template. The
registry is authoritative only with its existing independent checkpoint. A
different process/boot receives a new removal lease, never a previous use lease.
"""
from hashlib import sha256
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field

from live.contracts import Contract
from live.speaker_attribution import LOCAL_CLIENTS, SPEAKER_GRANT, _delete_ranges, _get
from live.speaker_named_reading import NAMED_READING, NAMED_VERSION, SpeakerNamedReading
from live.speaker_restore_fence import SpeakerRestoreFence, speaker_state_current
from live.speaker_subject_binding import remove_meeting_bindings
from live.store import LiveError, WB_SPK_OWNER_LOOKUP, WB_SPK_SAMPLE_ACTIVE_WHERE, require

SAMPLE = "wb_speaker_profile_sample"
PROFILE = "wb_speaker_profile"
MATCH_SCOPE = "wb_speaker_profile_match_scope"
UNAVAILABLE = "本机发言人清理不可用"
PROTECTED = "清理待处理：暂时无法核对本机发言人授权记录"
OPAQUE = re.compile(r"[0-9a-f]{32}\Z")
LEASE_SECONDS = 30


class OwnerRevocation(Contract):
    expected_version: int = Field(ge=1)


class RemoveClaim(Contract):
    sample_version: int = Field(ge=1)
    purpose: Literal["remove"]


class RemoveReceipt(Contract):
    sample_version: int = Field(ge=1)
    lease: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    outcome: Literal["removed", "unallocated", "unavailable"]


def _rows(db, kinds, project, *, owner=None, meeting=None):
    placeholders = ",".join("?" for _ in kinds)
    sql = f"SELECT id,data FROM records WHERE kind IN ({placeholders}) AND json_extract(data,'$.project_id')=?"
    args = [*kinds, project]
    if owner is not None:
        sql += " AND json_extract(data,'$.owner_id')=?"
        args.append(owner)
    if meeting is not None:
        sql += " AND json_extract(data,'$.meeting_id')=?"
        args.append(meeting)
    return [(key, json.loads(raw)) for key, raw in db.execute(sql + " ORDER BY id", args)]


def freeze_speaker_sample(db, wb, sid, sample):
    """Shared by ordinary cleanup and the optional active profile coordinator."""
    if sample["state"] in {"cleanup_pending", "removed"}:
        return
    sample = dict(sample)
    sample.update(state="cleanup_pending", version=sample["version"] + 1)
    sample.pop("lease", None)
    if sample.get("vault_store_issued") is False:
        # No native write could have been authorized. It is not a physical
        # erasure receipt and says nothing about unauthorized/off-app copies.
        sample = _tombstone(sample, "never_issued")
    else:
        # Drop source ranges, consent material and enrollment details once
        # read permission ends; only authenticated erasure needs to remain.
        # Keep only the opaque source ID while removal is pending so active
        # enrollment cannot duplicate the same segment before erasure settles.
        source_id = (sample.get("source") or {}).get("segment_id")
        sample = {k: sample[k] for k in ("profile_id", "project_id", "owner_id", "meeting_id", "version", "state",
                                       "vault_store_issued", "vault_physical_version", "vault_model_generation") if k in sample}
        sample["source"] = {"segment_id": source_id}
    wb.store._put(db, SAMPLE, sid, sample)
    profile = _get(db, PROFILE, sample["profile_id"])
    if profile and profile.get("project_id") == sample["project_id"] and profile.get("owner_id") == sample["owner_id"]:
        profile["inventory_version"] = profile.get("inventory_version", 0) + 1
        wb.store._put(db, PROFILE, sample["profile_id"], profile)


def _tombstone(sample, physical):
    return {**{k: sample[k] for k in ("profile_id", "project_id", "owner_id", "meeting_id", "version")},
            "state": "removed", "physical_cleanup": physical}


class SpeakerCleanup:
    def __init__(self, wb, *, roots, token=None, now=time.time):
        self.wb = wb
        self.token = token
        self.now = now
        self.reading_eraser = SpeakerNamedReading(SimpleNamespace(wb=wb), **roots)
        self._owner_avail_lock = threading.Lock()
        self._owner_avail_ver = -1
        self._owner_avail_cache = {}

    def resume_ledger(self, roots):
        if getattr(self.wb.store, "_speaker_restore_fence", None) is not None:
            return  # Active synthetic coordinator already installed it.
        fence = SpeakerRestoreFence(self.wb.store.path, roots["authority_root"], roots["backup_root"])
        # No marker creation, schema migration, filesystem probing, or blessing
        # a restored image just to make cleanup go through.
        if not fence._location_is_independent():
            return
        with self.wb.store.read_transaction() as db:
            present = db.execute("SELECT 1 FROM records WHERE kind GLOB 'wb_speaker_*' LIMIT 1").fetchone()
            if not present:
                return
            fence.initialized = fence.schema_present(db)
        if fence.initialized:
            self.wb.store._speaker_restore_fence = fence

    @staticmethod
    def _meeting_has_records(db, mid, project):
        # Loose index scan over PK/idx_records_meeting_id: kind >= 'wb_speaker_'
        # AND kind < 'wb_speaker`' is strictly equivalent to BINARY GLOB 'wb_speaker_*'
        # and automatically covers any future wb_speaker_* record kind.
        return bool(db.execute("""WITH RECURSIVE spk_kinds(k) AS (
                SELECT (
                    SELECT kind FROM records
                    WHERE kind >= 'wb_speaker_' AND kind < 'wb_speaker`'
                    ORDER BY kind LIMIT 1
                )
                UNION ALL
                SELECT (
                    SELECT kind FROM records
                    WHERE kind > spk_kinds.k AND kind < 'wb_speaker`'
                    ORDER BY kind LIMIT 1
                )
                FROM spk_kinds
                WHERE spk_kinds.k IS NOT NULL
            )
            SELECT 1 FROM spk_kinds
            WHERE spk_kinds.k IS NOT NULL AND (
                EXISTS (
                    SELECT 1 FROM records r
                    WHERE r.kind = spk_kinds.k AND r.id = ?
                      AND json_extract(r.data,'$.project_id') = ?
                      AND NOT (r.kind = 'wb_speaker_profile_sample'
                               AND json_extract(r.data,'$.state') IS 'removed')
                )
                OR EXISTS (
                    SELECT 1 FROM records r
                    WHERE r.kind = spk_kinds.k AND r.id >= ? AND r.id < ?
                      AND json_extract(r.data,'$.project_id') = ?
                      AND NOT (r.kind = 'wb_speaker_profile_sample'
                               AND json_extract(r.data,'$.state') IS 'removed')
                )
                OR EXISTS (
                    SELECT 1 FROM records r
                    WHERE r.kind = spk_kinds.k AND json_extract(r.data,'$.meeting_id') = ?
                      AND json_extract(r.data,'$.project_id') = ?
                      AND NOT (r.kind = 'wb_speaker_profile_sample'
                               AND json_extract(r.data,'$.state') IS 'removed')
                )
            )
            LIMIT 1""", (mid, project, mid + ":", mid + ";", project, mid, project)).fetchone())

    def _member(self, db, actor, role):
        found = _get(db, "member", actor["id"])
        require(found and found.get("enabled") and found["role"] == role
                and found["project_id"] == actor["project_id"], UNAVAILABLE, 404)
        return found

    def _require_checkpoint(self, db):
        require(speaker_state_current(self.wb.store, db), PROTECTED, 409, state="cleanup_pending")

    @staticmethod
    def _owned(row, owner):
        return row and row.get("project_id") == owner["project_id"] and row.get("owner_id") == owner["id"]

    def meeting_available(self, actor, mid):
        try:
            self.meeting_status(actor, mid)
            return True
        except LiveError:
            return False

    def owner_available(self, actor):
        store = self.wb.store
        active = getattr(store._tx_local, "active", None)
        key = (actor["id"], actor["project_id"])
        if not active:
            ver = store.sync_external_version()
            with self._owner_avail_lock:
                if self._owner_avail_ver == ver and key in self._owner_avail_cache:
                    return self._owner_avail_cache[key]
        else:
            ver = None
        with store.read_transaction() as db:
            row = _get(db, "member", actor["id"])
            result = bool(row and row.get("enabled") and row["role"] == "owner"
                          and row["project_id"] == actor["project_id"]
                          and self._owner_has_records(db, row))
        if ver is not None and store.sync_external_version() == ver:
            with self._owner_avail_lock:
                if self._owner_avail_ver != ver:
                    self._owner_avail_cache.clear()
                    self._owner_avail_ver = ver
                if len(self._owner_avail_cache) >= 64:
                    self._owner_avail_cache.clear()
                self._owner_avail_cache[key] = result
        return result

    @staticmethod
    def _owner_has_records(db, actor):
        params = (actor["project_id"], actor["id"])
        try:
            # A single owner in sqlite_stat1 can tempt older SQLite versions
            # into a scan. Keep the bounded expression seek on the owner index.
            return db.execute(
                f"SELECT 1 FROM records INDEXED BY idx_wb_spk_owner_rec WHERE {WB_SPK_OWNER_LOOKUP} LIMIT 1",
                params,
            ).fetchone()
        except sqlite3.OperationalError as exc:
            # Old stores may lack the index or have an incompatible partial predicate.
            if str(exc).lower() not in ("no such index: idx_wb_spk_owner_rec", "no query solution"):
                raise
            return db.execute(
                f"SELECT 1 FROM records WHERE {WB_SPK_OWNER_LOOKUP} LIMIT 1", params,
            ).fetchone()

    def recover(self):
        """Resume already retired outputs and freeze positively invalid records.

        This reads only bound metadata. Do not call the experiment's snapshot,
        source verification, model, archive/track, or Keychain code on restart.
        """
        if not getattr(self.wb.store, "_speaker_restore_fence", None):
            return
        with self.wb.store.transaction() as db:
            if not speaker_state_current(self.wb.store, db):
                return
            for sid, raw in db.execute("""SELECT id,data FROM records WHERE kind=?
                    AND json_extract(data,'$.state') IN ('waiting_vault','prepared','active')""", (SAMPLE,)).fetchall():
                sample = json.loads(raw)
                mid = sample["meeting_id"]
                consent, source = sample.get("consent") or {}, sample.get("source") or {}
                grant = _get(db, SPEAKER_GRANT, mid)
                owner = _get(db, "member", sample["owner_id"])
                if (not grant or not grant.get("enabled") or grant.get("owner_id") != sample["owner_id"]
                        or grant.get("project_id") != sample["project_id"] or grant.get("version") != source.get("grant")
                        or not owner or not owner.get("enabled") or owner["role"] != "owner"
                        or owner["project_id"] != sample["project_id"]
                        or (isinstance(expires := consent.get("expires_at"), (int, float)) and expires <= self.now())):
                    db.execute("PRAGMA secure_delete=ON")
                    freeze_speaker_sample(db, self.wb, sid, sample)
            for rid, raw in db.execute("""SELECT id,data FROM records WHERE kind=?
                    AND json_extract(data,'$.state') IN ('pending','ready')""", (NAMED_READING,)).fetchall():
                entry = json.loads(raw)
                grant = _get(db, SPEAKER_GRANT, entry["meeting_id"])
                owner = _get(db, "member", entry["owner_id"])
                if (not grant or not grant.get("enabled") or grant.get("owner_id") != entry["owner_id"]
                        or grant.get("project_id") != entry["project_id"]
                        or grant.get("version") != entry["manifest"].get("authorization_version")
                        or not owner or not owner.get("enabled") or owner["role"] != "owner"
                        or owner["project_id"] != entry["project_id"]):
                    self.wb.store._put(db, NAMED_READING, rid, {**entry, "state": "retired"})
        self.cleanup_readings()

    def _retire_named(self, db, project, mid, owner=None):
        for key, entry in _rows(db, (NAMED_READING,), project, meeting=mid, owner=owner):
            if entry["state"] != "retired":
                self.wb.store._put(db, NAMED_READING, key, {**entry, "state": "retired"})

    def fence_meeting_deletion(self, db, mid, project, owner_id):
        if not self._meeting_has_records(db, mid, project):
            return False
        self._require_checkpoint(db)
        from live.speaker_attribution import remove_meeting_attributions
        from live.speaker_audit_binding import remove_meeting_audit_bindings
        from live.speaker_match_qa import remove_match_qa_meeting

        grant = _get(db, SPEAKER_GRANT, mid)
        managed = _rows(db, (SAMPLE, NAMED_READING), project, meeting=mid)
        require((grant is None or grant.get("owner_id") == owner_id)
                and all(data["owner_id"] == owner_id for _, data in managed if data["state"] != "removed"),
                PROTECTED, 409, state="cleanup_pending")
        for sid, row in _rows(db, (SAMPLE,), project, owner=owner_id, meeting=mid):
            freeze_speaker_sample(db, self.wb, sid, row)
        self._retire_named(db, project, mid)
        remove_meeting_attributions(db, mid, project)
        remove_meeting_bindings(db, project, mid)
        remove_meeting_audit_bindings(db, mid, project)
        remove_match_qa_meeting(db, mid, project)
        db.execute("DELETE FROM records WHERE kind IN (?,?) AND id=? AND json_extract(data,'$.project_id')=?",
                   (MATCH_SCOPE, NAMED_VERSION, mid, project))
        return True

    def meeting_status(self, actor, mid):
        with self.wb.store.read_transaction() as db:
            owner = self._member(db, actor, "owner")
            meet = _get(db, "wb_meeting", mid)
            require(meet and meet["project_id"] == owner["project_id"], UNAVAILABLE, 404)
            grant = _get(db, SPEAKER_GRANT, mid)
            rows = _rows(db, (SAMPLE, NAMED_READING), owner["project_id"], meeting=mid, owner=owner["id"])
            # No status or metadata for a never-onboarded meeting or another owner's records.
            require(self._owned(grant, owner) or rows, UNAVAILABLE, 404)
            if not speaker_state_current(self.wb.store, db):
                return {"state": "cleanup_pending", "reason": "checkpoint_unavailable"}
            return {"state": "can_revoke" if self._owned(grant, owner) and grant.get("enabled") else "off",
                    "version": grant["version"] if self._owned(grant, owner) else None}

    def revoke_meeting(self, actor, mid, expected):
        with self.wb.store.transaction() as db:
            owner = self._member(db, actor, "owner")
            grant = _get(db, SPEAKER_GRANT, mid)
            meet = _get(db, "wb_meeting", mid)
            require(meet and meet["project_id"] == owner["project_id"] and self._owned(grant, owner), UNAVAILABLE, 404)
            self._require_checkpoint(db)
            require(grant["version"] == expected, "授权状态已更新，请刷新后操作", 409)
            db.execute("PRAGMA secure_delete=ON")
            project = owner["project_id"]
            for sid, row in _rows(db, (SAMPLE,), project, owner=owner["id"], meeting=mid):
                freeze_speaker_sample(db, self.wb, sid, row)
            self._retire_named(db, project, mid, owner=owner["id"])
            if grant["enabled"]:
                from live.speaker_confirmed_evidence import retire_meeting_confirmed_links
                from live.speaker_match_qa import remove_match_qa_meeting

                remove_match_qa_meeting(db, mid, project)
                retire_meeting_confirmed_links(db, self.wb, mid, project)
                remove_meeting_bindings(db, project, mid)
                _delete_ranges(db, project, mid)
                grant.update(version=grant["version"] + 1, enabled=False)
                self.wb.store._put(db, SPEAKER_GRANT, mid, grant)
                match = _get(db, MATCH_SCOPE, mid)
                if self._owned(match, owner):
                    match.update(version=match["version"] + 1, enabled=False, expires_at=0, basis_digest=None)
                    self.wb.store._put(db, MATCH_SCOPE, mid, match)
        return {**self.after_meeting_deletion(mid, project), "version": grant["version"], "authorization": "off"}

    def revoke_sample(self, actor, sid, expected):
        with self.wb.store.transaction() as db:
            owner = self._member(db, actor, "owner")
            row = _get(db, SAMPLE, sid)
            require(self._owned(row, owner), UNAVAILABLE, 404)
            self._require_checkpoint(db)
            require(row["version"] == expected, "样本状态已变更", 409)
            db.execute("PRAGMA secure_delete=ON")
            freeze_speaker_sample(db, self.wb, sid, row)
            current = _get(db, SAMPLE, sid)
            return {"state": current["state"], "version": current["version"]}

    def forget_profile(self, actor, pid, expected):
        with self.wb.store.transaction() as db:
            owner = self._member(db, actor, "owner")
            profile = _get(db, PROFILE, pid)
            require(self._owned(profile, owner), UNAVAILABLE, 404)
            self._require_checkpoint(db)
            require(profile["version"] == expected, "人物档案版本已变化", 409)
            db.execute("PRAGMA secure_delete=ON")
            rows = [item for item in _rows(db, (SAMPLE,), owner["project_id"], owner=owner["id"])
                    if item[1]["profile_id"] == pid]
            for sid, row in rows:
                freeze_speaker_sample(db, self.wb, sid, row)
            current = _get(db, PROFILE, pid)
            if current["state"] != "forgotten":
                current.update(state="forgotten", version=current["version"] + 1,
                               inventory_version=current.get("inventory_version", 0) + 1)
                self.wb.store._put(db, PROFILE, pid, current)
            pending = sum(_get(db, SAMPLE, sid)["state"] == "cleanup_pending" for sid, _ in rows)
            return {"state": "cleanup_pending" if pending else "voice_authorization_off",
                    "version": current["version"], "pending_samples": pending}

    def cleanup_readings(self, *, project=None, mid=None, owner=None):
        # Reuse the verified unlink primitive only; don't invoke sweep(),
        # snapshot, current named projection, audio, or model code.
        eraser = self.reading_eraser
        if eraser.path is None:
            return
        with eraser.lock, self.wb.store.transaction() as db:
            if not speaker_state_current(self.wb.store, db):
                return
            if project is None:
                targets = [(k, json.loads(raw)) for k, raw in db.execute("""SELECT id,data FROM records
                           WHERE kind=? AND json_extract(data,'$.state')='retired'""", (NAMED_READING,))]
            else:
                targets = _rows(db, (NAMED_READING,), project, meeting=mid, owner=owner)
            for key, entry in targets:
                if entry["state"] != "retired":
                    continue
                try:
                    with eraser._folder() as fd:
                        eraser._cleanup_entry(fd, entry)
                except (OSError, ValueError):
                    continue
                db.execute("PRAGMA secure_delete=ON")
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (NAMED_READING, key))

    def after_meeting_deletion(self, mid, project):
        self.cleanup_readings(project=project, mid=mid)
        with self.wb.store.read_transaction() as db:
            if not speaker_state_current(self.wb.store, db):
                return {"state": "cleanup_pending", "reason": "checkpoint_unavailable"}
            named = _rows(db, (NAMED_READING,), project, meeting=mid)
            samples = _rows(db, (SAMPLE,), project, meeting=mid)
            pending = sum(row["state"] == "cleanup_pending" for _, row in samples)
            return {"state": "cleanup_pending" if named or pending else "settled",
                    "pending_readings": len(named), "pending_samples": pending}

    def owner_status(self, actor, *, retry=False):
        with self.wb.store.read_transaction() as db:
            owner = self._member(db, actor, "owner")
            project, oid = owner["project_id"], owner["id"]
            profiles = _rows(db, (PROFILE,), project, owner=oid)
            samples = _rows(db, (SAMPLE,), project, owner=oid)
            named = _rows(db, (NAMED_READING,), project, owner=oid)
            require(profiles or samples or named or self._owner_has_records(db, owner), UNAVAILABLE, 404)
            if not speaker_state_current(self.wb.store, db):
                return {"state": "cleanup_pending", "reason": "checkpoint_unavailable"}
        if retry:
            self.cleanup_readings(project=project, owner=oid)
            return self.owner_status(actor)
        return {"state": "cleanup_pending" if any(s["state"] == "cleanup_pending" for _, s in samples)
                or any(n["state"] == "retired" for _, n in named) else "available_for_revocation",
                "samples": [{"id": sid, "version": row["version"], "state": row["state"]}
                            for sid, row in samples if row["state"] != "removed"],
                "profiles": [{"id": pid, "version": row["version"]} for pid, row in profiles
                             if row["state"] != "forgotten"],
                "pending_readings": sum(n["state"] == "retired" for _, n in named)}

    def _native_owner(self, db, actor):
        self._require_checkpoint(db)
        agent = self._member(db, actor, "agent")
        owners = db.execute("""SELECT id FROM records WHERE kind='member' AND json_extract(data,'$.project_id')=?
                  AND json_extract(data,'$.role')='owner' AND json_extract(data,'$.enabled')=1 LIMIT 2""",
                  (agent["project_id"],)).fetchall()
        require(len(owners) == 1, UNAVAILABLE, 404)
        return agent, {"id": owners[0][0], "project_id": agent["project_id"]}

    @staticmethod
    def _is_native_pending(row):
        return (row["state"] == "cleanup_pending" and row.get("vault_store_issued") is True
                and type(row.get("vault_physical_version")) is int and row["vault_physical_version"] > 0)

    def _opaque(self, sid, row):
        require(OPAQUE.fullmatch(sid) and isinstance(row["profile_id"], str)
                and OPAQUE.fullmatch(row["profile_id"]), UNAVAILABLE, 404)
        payload = {"sample_id": sid, "profile_id": row["profile_id"], "sample_version": row["version"],
                   "physical_version": row["vault_physical_version"], "purpose": "remove"}
        if isinstance(gen := row.get("vault_model_generation"), str):
            payload["model_generation"] = gen
        return payload

    def pending(self, actor):
        with self.wb.store.read_transaction() as db:
            _, owner = self._native_owner(db, actor)
            items = []
            cursor = None
            while len(items) < 20:
                if cursor is None:
                    rows = db.execute(
                        f"""SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}
                        AND json_extract(data,'$.project_id')=?
                        AND json_extract(data,'$.state')='cleanup_pending'
                        AND json_extract(data,'$.owner_id')=?
                        ORDER BY id LIMIT 48""",
                        (owner["project_id"], owner["id"]),
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"""SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}
                        AND json_extract(data,'$.project_id')=?
                        AND json_extract(data,'$.state')='cleanup_pending'
                        AND json_extract(data,'$.owner_id')=?
                        AND id>?
                        ORDER BY id LIMIT 48""",
                        (owner["project_id"], owner["id"], cursor),
                    ).fetchall()
                if not rows:
                    break
                cursor = rows[-1][0]
                for sid, raw in rows:
                    row = json.loads(raw)
                    if self._is_native_pending(row) and not self._current_lease(row):
                        items.append(self._opaque(sid, row))
                        if len(items) == 20:
                            break
                if len(rows) < 48:
                    break
            return {"project_id": owner["project_id"], "owner_id": owner["id"], "items": items}

    def _current_lease(self, row):
        lease = row.get("lease") or {}
        return lease.get("boot") == self.wb.boot_id and lease.get("until", 0) > self.now()

    def _pending_sample(self, db, owner, sid, version):
        row = _get(db, SAMPLE, sid)
        require(self._owned(row, owner) and self._is_native_pending(row), UNAVAILABLE, 404)
        require(row["version"] == version, "清理任务版本已变更", 409)
        return row

    def claim(self, actor, sid, change):
        with self.wb.store.transaction() as db:
            agent, owner = self._native_owner(db, actor)
            row = self._pending_sample(db, owner, sid, change.sample_version)
            require(not self._current_lease(row), "清理正在进行", 409)
            lease = secrets.token_urlsafe(32)
            row["lease"] = {"digest": sha256(lease.encode()).hexdigest(), "boot": self.wb.boot_id,
                            "agent_id": agent["id"], "until": self.now() + LEASE_SECONDS, "purpose": "maintenance_remove"}
            self.wb.store._put(db, SAMPLE, sid, row)
            return {**self._opaque(sid, row), "lease": lease}

    def receipt(self, actor, sid, change):
        with self.wb.store.transaction() as db:
            agent, owner = self._native_owner(db, actor)
            row = self._pending_sample(db, owner, sid, change.sample_version)
            lease = row.get("lease") or {}
            require(self._current_lease(row) and lease.get("purpose") == "maintenance_remove"
                    and lease.get("agent_id") == agent["id"]
                    and hmac.compare_digest(lease.get("digest", ""), sha256(change.lease.encode()).hexdigest()),
                    "清理任务已失效", 409)
            db.execute("PRAGMA secure_delete=ON")
            if change.outcome in {"removed", "unallocated"}:
                row = _tombstone(row, "verified_removed" if change.outcome == "removed" else "unallocated")
            else:
                row.pop("lease", None)
            self.wb.store._put(db, SAMPLE, sid, row)
            return {"state": row["state"], "sample_version": row["version"]}


def register_speaker_cleanup(app, wb, body):
    roots = {"managed_root": app.config.get("WORKBENCH_SPEAKER_READING_ROOT"),
             "authority_root": app.config.get("WORKBENCH_SPEAKER_AUTHORITY_ROOT"),
             "backup_root": app.config.get("WORKBENCH_SPEAKER_BACKUP_ROOT")}
    cleanup = wb.speaker_cleanup = SpeakerCleanup(wb, roots=roots,
                                                  token=app.config.get("WORKBENCH_SPEAKER_CLEANUP_TOKEN"))
    cleanup.resume_ledger(roots)

    def local(role):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == role, UNAVAILABLE, 404)

    def native():
        local("agent")
        token = cleanup.token
        presented = request.headers.get("X-Vera-Speaker-Cleanup-Token", "")
        require(token and len(token) >= 32 and hmac.compare_digest(presented.encode(), token.encode()), UNAVAILABLE, 404)

    @app.get("/live/v2/speaker-cleanup")
    def speaker_cleanup_status():
        local("owner")
        return jsonify(cleanup.owner_status(g.member))

    @app.post("/live/v2/speaker-cleanup/retry")
    def speaker_cleanup_retry():
        local("owner")
        return jsonify(cleanup.owner_status(g.member, retry=True))

    @app.get("/live/v2/meetings/<mid>/speaker-cleanup")
    def speaker_cleanup_meeting_status(mid):
        local("owner")
        return jsonify(cleanup.meeting_status(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/speaker-cleanup/revoke")
    def speaker_cleanup_revoke_meeting(mid):
        local("owner")
        return jsonify(cleanup.revoke_meeting(g.member, mid, body(OwnerRevocation).expected_version))

    @app.post("/live/v2/speaker-cleanup/samples/<sid>/revoke")
    def speaker_cleanup_revoke_sample(sid):
        local("owner")
        return jsonify(cleanup.revoke_sample(g.member, sid, body(OwnerRevocation).expected_version))

    @app.post("/live/v2/speaker-cleanup/profiles/<pid>/forget")
    def speaker_cleanup_forget_profile(pid):
        local("owner")
        return jsonify(cleanup.forget_profile(g.member, pid, body(OwnerRevocation).expected_version))

    @app.get("/internal/live/v2/speaker-cleanup/pending")
    def speaker_cleanup_native_pending():
        native()
        return jsonify(cleanup.pending(g.member))

    @app.post("/internal/live/v2/speaker-cleanup/samples/<sid>/claim")
    def speaker_cleanup_native_claim(sid):
        native()
        return jsonify(cleanup.claim(g.member, sid, body(RemoveClaim)))

    @app.post("/internal/live/v2/speaker-cleanup/samples/<sid>/receipt")
    def speaker_cleanup_native_receipt(sid):
        native()
        return jsonify(cleanup.receipt(g.member, sid, body(RemoveReceipt)))
