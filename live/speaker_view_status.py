"""Opaque, local-only invalidation of ephemeral synthetic speaker views.

This is an invalidator, never an authorization to read. Protected routes still
perform their original object- and purpose-specific checks. Read a bounded,
owner-scoped projection in the caller's ordinary SQLite read transaction;
only neutral per-scope revisions are stored; no private response cache, bookmark or bearer credential.
"""
import hashlib
import hmac
import json
import secrets
import time

from flask import g, jsonify, request

from live.speaker_attribution import LOCAL_CLIENTS, UNAVAILABLE, _get
from live.store import require,LiveError

# Generation rows contain no transcript, title, name, recording, template or token.
# Each row is scoped to exactly one meeting or one owner; ordinary Ask/history writes never touch them.
TABLE="speaker_view_scope_v1"
MEETING_FIELDS=("state","created_at","project_id","data_scope","input_kind","mode","capture_epochs","recordings")
SEGMENT_FIELDS=("type","meeting_id","revision","text","segment_id","capture_epoch","source","audio_start_ms","audio_end_ms","transcript_disputed")
MEETING_KINDS=("wb_speaker_local_grant","wb_speaker_local_label","wb_speaker_stable_window","wb_speaker_evidence_link",
               "wb_speaker_evidence_history","wb_speaker_named_reading","wb_speaker_named_version","wb_speaker_profile_match_scope")
OWNER_KINDS=("wb_speaker_profile","wb_speaker_profile_sample","wb_speaker_evidence_person")
TRIGGER_PREFIX="speaker_view_scope_v1_"


def _quoted(values):
    return ",".join("'"+v+"'" for v in values) # Static implementation constants only.


def _install(db):
    db.execute(f"CREATE TABLE IF NOT EXISTS {TABLE}(scope TEXT PRIMARY KEY, generation INTEGER NOT NULL)")
    kinds=_quoted(MEETING_KINDS+OWNER_KINDS+("wb_meeting","wb_segment"))
    def scope(side):
        r=f"{side}.data";key=f"{side}.id"
        return f"""CASE WHEN {side}.kind IN ({_quoted(OWNER_KINDS)}) THEN
          'o:'||json_extract({r},'$.project_id')||':'||json_extract({r},'$.owner_id')
          WHEN {side}.kind='wb_segment' THEN 'm:'||json_extract({r},'$.meeting_id')
          WHEN {side}.kind='wb_meeting' THEN 'm:'||{key}
          ELSE 'm:'||substr({key},1,instr({key}||':',':')-1) END"""
    def bump(side,extra=""):
        sc=scope(side)
        return f"""INSERT INTO {TABLE}(scope,generation) SELECT ({sc}),1 WHERE ({sc}) IS NOT NULL {extra}
                   ON CONFLICT(scope) DO UPDATE SET generation=generation+1;"""
    def changed(fields):
        return " OR ".join(f"json_extract(OLD.data,'$.{k}') IS NOT json_extract(NEW.data,'$.{k}')" for k in fields)
    for op,side in (("insert","NEW"),("update","NEW"),("delete","OLD")):
        condition=f"{side}.kind IN ({kinds})"
        if op=="update":
            condition=f"(OLD.kind IN ({kinds}) OR {condition}) AND (OLD.kind!=NEW.kind OR OLD.id!=NEW.id OR CASE NEW.kind WHEN 'wb_meeting' THEN ({changed(MEETING_FIELDS)}) WHEN 'wb_segment' THEN ({changed(SEGMENT_FIELDS)}) ELSE OLD.data IS NOT NEW.data END)"
        if op=="insert":
            # A never-labelled new transcript cannot revoke an already-visible name or quote.
            # A once-labelled missing row which reappears can, and is covered.
            condition+=" AND (NEW.kind!='wb_segment' OR EXISTS(SELECT 1 FROM records WHERE kind='wb_speaker_local_label' AND id=NEW.id))"
        # Stable windows are append-only, in chronological order; pre-existing labels cannot depend
        # on a strictly later window beyond the approved source. Covered gaps or overlap do invalidate.
        if op=="insert":
            existing_ins = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (f"{TRIGGER_PREFIX}{op}",),
            ).fetchone()
            if existing_ins and "CROSS JOIN" not in (existing_ins[0] or ""):
                db.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_PREFIX}{op}")
            condition+= """ AND (NEW.kind!='wb_speaker_stable_window' OR EXISTS(
              SELECT 1 FROM records l CROSS JOIN records s ON s.kind='wb_segment' AND s.id=l.id
              WHERE l.kind='wb_speaker_local_label' AND l.id>=substr(NEW.id,1,instr(NEW.id,':'))
              AND l.id<substr(NEW.id,1,instr(NEW.id,':')-1)||';'
              AND json_extract(s.data,'$.capture_epoch')=json_extract(NEW.data,'$.capture_epoch')
              AND json_extract(s.data,'$.source')=json_extract(NEW.data,'$.source')
              AND json_extract(s.data,'$.audio_end_ms')>coalesce(json_extract(NEW.data,'$.gap_begin_ms'),json_extract(NEW.data,'$.start_ms'))
              AND json_extract(s.data,'$.audio_start_ms')<json_extract(NEW.data,'$.end_ms')))"""
        action=bump(side)+(bump("OLD","AND ("+scope("OLD")+") IS NOT ("+scope("NEW")+")") if op=="update" else "")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {TRIGGER_PREFIX}{op} AFTER {op} ON records WHEN {condition} BEGIN {action} END")
    # A risk card's private association is independent of general audit churn. Watch only
    # the affected meeting, including removal of the last association and recreation.
    for op,side in (("insert","NEW"),("update","NEW"),("delete","OLD")):
        def audit_scope(r):
            return f"""CASE {r}.kind WHEN 'wb_claim_audit' THEN {r}.id ELSE json_extract({r}.data,'$.meeting_id') END"""
        def audit_effect(r):
            m=audit_scope(r)
            return f"""INSERT INTO {TABLE}(scope,generation) SELECT 'm:'||({m}),1
               WHERE ({m}) IS NOT NULL AND ({r}.kind='wb_speaker_audit_binding' OR
                ({r}.kind='wb_claim_audit' AND EXISTS(SELECT 1 FROM records b
                 WHERE b.kind='wb_speaker_audit_binding' AND b.id>={r}.id||':' AND b.id<{r}.id||';')))
               ON CONFLICT(scope) DO UPDATE SET generation=generation+1;"""
        condition=f"{side}.kind IN ('wb_claim_audit','wb_speaker_audit_binding')"
        action=audit_effect(side)
        if op=="update":
            condition=f"({condition} OR OLD.kind IN ('wb_claim_audit','wb_speaker_audit_binding')) AND (OLD.data IS NOT NEW.data OR OLD.kind!=NEW.kind OR OLD.id!=NEW.id)"
            action+=audit_effect("OLD")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {TRIGGER_PREFIX}audit_{op} AFTER {op} ON records WHEN {condition} BEGIN {action} END")
    db.execute(f"""CREATE INDEX IF NOT EXISTS {TRIGGER_PREFIX}owner_grants ON records(
        json_extract(data,'$.project_id'),json_extract(data,'$.owner_id'),id) WHERE kind='wb_speaker_local_grant'""")
    # Indexed clock transitions, without scanning old audio windows or ordinary meetings.
    for kind,field,alias in (("wb_speaker_evidence_history","expires_at","history"),("wb_speaker_profile_match_scope","expires_at","match"),
                             ("wb_speaker_profile_sample","consent.expires_at","sample")):
        db.execute(f"""CREATE INDEX IF NOT EXISTS {TRIGGER_PREFIX}{alias}_expiry ON records(
          json_extract(data,'$.project_id'),json_extract(data,'$.owner_id'),json_extract(data,'$.{field}')) WHERE kind='{kind}'""")


class SpeakerViewStatus:
    def __init__(self, wb):
        self.wb,self.key,self.now=wb,secrets.token_bytes(32),time.time
        from live.speaker_restore_fence import require_current_speaker_state
        self.ready=False
        with wb.store.transaction() as db:
            try: require_current_speaker_state(wb.store,db)
            except LiveError: return
            if db.execute("SELECT 1 FROM records WHERE kind='project' AND coalesce(json_extract(data,'$.data_scope'),'')!='synthetic' LIMIT 1").fetchone():
                return
            _install(db)
            self.ready=True

    def stamp(self, db, actor):
        # The restore fence may reject this database, but a different project's activity must not change our stamp.
        from live.speaker_restore_fence import require_current_speaker_state
        require_current_speaker_state(self.wb.store,db)
        require(self.ready,UNAVAILABLE,404)
        member=_get(db,"member",actor["id"])
        require(actor.get("role")=="owner" and member and member.get("enabled") and member.get("role")=="owner"
                and member["project_id"]==actor.get("project_id"),UNAVAILABLE,404)
        pid,owner=member["project_id"],member["id"];project=_get(db,"project",pid)
        require(project and project.get("data_scope")=="synthetic",UNAVAILABLE,404)
        require(db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name IN (?,?,?,?,?,?)",
                tuple(TRIGGER_PREFIX+x+op for x in ("","audit_") for op in ("insert","update","delete"))).fetchone()[0]==6,UNAVAILABLE,409)
        digest=hmac.new(self.key,digestmod=hashlib.sha256)
        def put(*parts):
            raw=json.dumps(parts,separators=(",",":")).encode()
            digest.update(len(raw).to_bytes(4,"big"));digest.update(raw)
        put(self.wb.boot_id,pid,owner)
        row=db.execute(f"SELECT generation FROM {TABLE} WHERE scope=?",("o:"+pid+":"+owner,)).fetchone()
        put(row[0] if row else 0)
        # Cost proportional to this owner's granted meetings, not windows, labeled segments or bytes of transcript.
        grants=db.execute(f"""SELECT r.id,json_extract(r.data,'$.version'),json_extract(r.data,'$.enabled'),coalesce(s.generation,0)
            FROM records r LEFT JOIN {TABLE} s ON s.scope='m:'||r.id
            WHERE r.kind='wb_speaker_local_grant' AND json_extract(r.data,'$.project_id')=?
            AND json_extract(r.data,'$.owner_id')=? ORDER BY r.id""",(pid,owner))
        for row in grants: put(*row)
        now=self.now()
        for kind,field in (("wb_speaker_evidence_history","expires_at"),("wb_speaker_profile_match_scope","expires_at"),
                           ("wb_speaker_profile_sample","consent.expires_at")):
            # MIN of currently future expiries follows an indexed range; every crossing alters the stamp even without a write.
            nearest=db.execute(f"""SELECT MIN(json_extract(data,'$.{field}')) FROM records WHERE kind='{kind}'
                AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
                AND json_extract(data,'$.{field}')>?""",(pid,owner,now)).fetchone()[0]
            put(kind,nearest)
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
