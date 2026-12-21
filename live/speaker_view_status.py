"""Opaque, local-only invalidation of ephemeral synthetic speaker views.

This is an invalidator, never an authorization to read. Protected routes still
perform their original object- and purpose-specific checks. Read a bounded,
owner-scoped projection in the caller's ordinary SQLite read transaction;
no new stored row, private response cache, bookmark or bearer credential.
"""
import hashlib
import hmac
import json
import secrets
import time

from flask import g, jsonify, request

from live.speaker_attribution import LOCAL_CLIENTS, UNAVAILABLE, _get
from live.store import require

LIMIT = 2048
MAX_BYTES = 3 * 1024 * 1024
GLOBAL = ("wb_speaker_profile", "wb_speaker_profile_sample", "wb_speaker_evidence_person",
          "wb_speaker_evidence_history", "wb_speaker_profile_match_scope")
MEETING = ("wb_speaker_local_label","wb_speaker_stable_window","wb_speaker_evidence_link",
           "wb_speaker_named_reading","wb_speaker_named_version")


class SpeakerViewStatus:
    def __init__(self, wb):
        self.wb, self.key, self.now = wb, secrets.token_bytes(32), time.time

    def stamp(self, db, actor):
        # Reject old/copy/restored SQLite before inspecting or releasing a view permission.
        # This is a boolean freshness fence, not material for a project-scoped stamp.
        from live.speaker_restore_fence import require_current_speaker_state
        require_current_speaker_state(self.wb.store, db)
        member = _get(db, "member", actor["id"])
        require(actor.get("role") == "owner" and member and member.get("enabled")
                and member.get("role") == "owner" and member["project_id"] == actor.get("project_id"), UNAVAILABLE, 404)
        pid, owner = member["project_id"], member["id"]
        project = _get(db, "project", pid)
        require(project and project.get("data_scope") == "synthetic", UNAVAILABLE, 404)
        digest = hmac.new(self.key, digestmod=hashlib.sha256)
        size = count = 0
        def add(*fields):
            nonlocal size, count
            raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
            size += len(raw); count += 1
            require(count <= LIMIT and size <= MAX_BYTES, UNAVAILABLE, 409)
            digest.update(len(raw).to_bytes(4, "big")); digest.update(raw)
        add(self.wb.boot_id,pid,owner)
        now = self.now()
        # A change in expiry/clock phase must invalidate even without a database write.
        def add_record(kind, key, raw):
            require(len(raw) <= MAX_BYTES, UNAVAILABLE, 409)
            row=json.loads(raw)
            deadline=row.get("expires_at") or (row.get("consent") or {}).get("expires_at")
            add(kind,key,row, bool(deadline and deadline <= now))
            return row
        def owner_rows(kinds):
            marks=",".join("?" for _ in kinds)
            return db.execute(f"""SELECT kind,id,data FROM records WHERE kind IN ({marks})
                AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                ORDER BY kind,id LIMIT ?""", (*kinds,pid,owner,LIMIT+1))
        for kind,key,raw in owner_rows(GLOBAL):
            add_record(kind,key,raw)
        for _, mid, grant_json in owner_rows(("wb_speaker_local_grant",)):
            grant=add_record("grant",mid,grant_json)
            if not grant.get("enabled"): continue
            meeting=_get(db,"wb_meeting",mid)
            if not meeting or meeting.get("project_id")!=pid or meeting.get("data_scope")!="synthetic" or meeting.get("mode")=="demo":
                add(mid,"unavailable");continue
            add(mid,*[meeting.get(k) for k in ("state","created_at","input_kind","mode","capture_epochs","recordings")])
            if meeting.get("state") not in {"active","ended"}: continue
            marks=",".join("?" for _ in MEETING)
            refs=set()
            # IDs of segment-bound records are '<meeting>:<segment>'. Never query private transcripts outside an owner-authorized synthetic meeting.
            for kind,key,raw in db.execute(f"""SELECT kind,id,data FROM records WHERE kind IN ({marks})
              AND (id=? OR (id>=? AND id<?)) AND json_extract(data,'$.project_id')=?
              ORDER BY kind,id LIMIT ?""",(*MEETING,mid,mid+":",mid+";",pid,LIMIT+1)):
                record=add_record(kind,key,raw)
                if kind=="wb_speaker_local_label" and record.get("authorization_version")==grant.get("version"):
                    refs.add(key)
            # Source correction/revision and acoustic basis are independent of label version. Only inspect
            # the explicitly named references, not whole meetings or any recording bodies.
            for key in sorted(refs):
                source = _get(db,"wb_segment",key) or {}
                add(key,*[source.get(k) for k in ("type","meeting_id","revision","capture_epoch","source",
                             "audio_start_ms","audio_end_ms","transcript_disputed","text")])
        return digest.hexdigest()


def register_speaker_view_status(app, wb):
    if not (app.config.get("TESTING") and app.config.get("WORKBENCH_SPEAKER_ATTRIBUTION_TEST")
            and app.extensions.get("speaker_attribution_synthetic")):
        return
    if "speaker_view_status_synthetic" in app.extensions:
        return
    service=wb.speaker_view_status=SpeakerViewStatus(wb)
    app.extensions["speaker_view_status_synthetic"]=service
    @app.get("/live/v2/speaker-privacy-status")
    def speaker_privacy_status():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"]=="owner",UNAVAILABLE,404)
        with wb.store.read_transaction() as db:
            stamp=service.stamp(db,g.member)
        return jsonify({"available":True,"stamp":stamp}),200,{"Cache-Control":"no-store"}
