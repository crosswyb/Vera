"""A bounded, local second listen for a disputed portion of a saved recording."""

import json
import re
import time
from uuid import uuid4

from live.speech_settings import LOCAL_SPEECH_PROVIDERS
from live.store import require
from live.transcript_refiner import collect_speech_hotwords, normalize_qwen_transcript


def _grant(wb, db, meeting, config):
    memory = wb.business_memory
    source = memory._read(db, "wb_business_memory_source", meeting["project_id"] + ":" + meeting["id"])
    version = meeting.get("audio_retranscription") or {}
    if (config.get("enabled") and version.get("state") == "completed" and version.get("provider") in LOCAL_SPEECH_PROVIDERS
            and memory._source_allowed(source, config, meeting)):
        return [config["epoch"], source["grant_id"], version["import_id"]]


def _recording(meeting, segment):
    return next((r for r in meeting.get("recordings", []) if r.get("epoch") == segment.get("capture_epoch")
                 and r.get("source") == segment.get("source") and r["state"] in {"saved", "partial"}
                 and (r.get("duration_ms") or 0) >= segment["audio_end_ms"]), None)


def _relisten_candidates(wb, db, project, config, now):
    grants = {}
    for record in db.execute(
        """SELECT s.data,m.data FROM records AS s CROSS JOIN records AS m
           ON m.kind='wb_meeting' AND m.id=json_extract(s.data,'$.meeting_id')
           WHERE s.kind='wb_segment'
             AND json_extract(s.data,'$.transcript_disputed')=1
             AND json_extract(s.data,'$.relisten_attempt.finished') IS NULL
             AND coalesce(json_extract(s.data,'$.manually_corrected'),0)=0
             AND coalesce(json_extract(s.data,'$.relisten_attempt.deadline'),0)<=?
             AND coalesce(json_extract(s.data,'$.relisten_attempt.count'),0)<2
             AND json_extract(m.data,'$.project_id')=?
             AND json_extract(m.data,'$.audio_retranscription.state')='completed'
           ORDER BY s.id""",
        (now, project),
    ):
        segment, meeting = map(json.loads, record)
        start, end = segment.get("audio_start_ms"), segment.get("audio_end_ms")
        if (segment.get("manually_corrected") or not isinstance(start, int) or not isinstance(end, int)
                or not 0 < end - start <= 30_000):
            continue
        mid = meeting["id"]
        if mid not in grants:
            grants[mid] = _grant(wb, db, meeting, config)
        grant = grants[mid]
        recording = _recording(meeting, segment)
        attempt = segment.get("relisten_attempt") or {}
        if (not grant or not recording or attempt.get("deadline", 0) > now
                or attempt.get("count", 0) >= 2):
            continue
        yield segment, meeting, grant, recording, start, end, attempt


def claim_relisten(wb, principal):
    project = principal["project_id"]
    with wb.store.read_transaction() as db:
        wb.store._acl(db, principal, project, {"agent"})
        memory = wb.business_memory
        config = memory._config(db, project)
        if not config["enabled"] or memory._learning_blocked(db):
            return {}
        if next(_relisten_candidates(wb, db, project, config, time.time()), None) is None:
            return {}
    with wb.store.transaction() as db:
        wb.store._acl(db, principal, project, {"agent"})
        memory = wb.business_memory
        config = memory._config(db, project)
        if not config["enabled"] or memory._learning_blocked(db):
            return {}
        now = time.time()
        candidate = next(_relisten_candidates(wb, db, project, config, now), None)
        if candidate is None:
            return {}
        segment, meeting, grant, recording, start, end, attempt = candidate
        lease = uuid4().hex
        segment["relisten_attempt"] = {"lease": lease, "count": attempt.get("count", 0) + 1,
                                      "revision": segment["revision"], "grant": grant, "deadline": now + 90}
        wb.store._put(db, "wb_segment", meeting["id"] + ":" + segment["id"], segment)
        return {"meeting_id": meeting["id"], "recording_id": recording["id"], "lease": lease,
                "start_ms": start, "end_ms": end, "from_ms": max(0, start - 2000),
                "until_ms": min(recording["duration_ms"], end + 2000),
                "provider": (meeting.get("audio_retranscription") or {}).get("provider") or "apple_local",
                "hotwords": collect_speech_hotwords(wb, db, meeting, limit=40, max_bytes=400)}


def _statement(text):
    return re.sub(r"\s+", " ", text.strip(" \r\n\t。.!！"))


def _support(wb, db, meeting, segment, text):
    # Matching applies to whole statements only. A repeated machine hypothesis
    # or an isolated polarity word has no independent evidentiary value.
    words = _statement(text)
    if len(words) < 8 or words not in {_statement(segment["text"]), _statement(segment.get("relisten_alternative") or "")}:
        return None
    mid = meeting["id"]
    for row in db.execute(
        """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
           AND json_extract(data,'$.manually_corrected')=1 ORDER BY id""",
        (mid + ":", mid + ";"),
    ):
        other = json.loads(row[0])
        if (other.get("type") != "transcript.final" or not other.get("manually_corrected")
                or other.get("transcript_disputed") or other.get("capture_epoch") != segment["capture_epoch"]
                or other.get("source") != segment["source"] or _statement(other["text"]) != words):
            continue
        start, end = other.get("audio_start_ms"), other.get("audio_end_ms")
        if isinstance(start, int) and isinstance(end, int) and end > start and (
                0 <= segment["audio_start_ms"] - end <= 8000 or 0 <= start - segment["audio_end_ms"] <= 8000):
            return {"id": other["id"], "revision": other["revision"]}


def finish_relisten(wb, principal, mid, lease, text, provider=None):
    with wb.store.transaction() as db:
        meeting = wb._meeting(db, principal, mid, True)
        project = meeting["project_id"]
        wb.store._acl(db, principal, project, {"agent"})
        config = wb.business_memory._config(db, project)
        grant = _grant(wb, db, meeting, config)
        row = db.execute("""SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                AND json_extract(data,'$.transcript_disputed')=1
                AND json_extract(data,'$.relisten_attempt.lease')=? LIMIT 1""",
                         (mid + ":", mid + ";", lease)).fetchone()
        require(bool(row), "复听依据已变化", 409)
        segment = json.loads(row[0])
        attempt = segment["relisten_attempt"]
        require(grant and grant == attempt["grant"] and attempt["revision"] == segment["revision"]
                and attempt["deadline"] > time.time() and not wb.business_memory._learning_blocked(db)
                and segment["transcript_disputed"] and not segment.get("manually_corrected")
                and _recording(meeting, segment), "复听依据或授权已变化", 409)
        actual_provider = (
            provider
            if provider in LOCAL_SPEECH_PROVIDERS
            else (meeting.get("audio_retranscription") or {}).get("provider")
        )
        normalized_text = (
            normalize_qwen_transcript(
                text,
                reference_texts=lambda: (segment.get("raw_asr_text") or "", segment.get("text") or ""),
                hotwords=lambda: collect_speech_hotwords(wb, db, meeting),
            )
            if (text and actual_provider == "qwen_local")
            else text
        )
        support = _support(wb, db, meeting, segment, normalized_text) if normalized_text else None
        if not support:
            segment["relisten_attempt"] = {"finished": True}
            wb.store._put(db, "wb_segment", mid + ":" + segment["id"], segment)
            return {"resolved": False}
        wb._replace_utterance(db, meeting, segment, principal["id"], text=normalized_text.strip(), relisten_support=support)
        wb._refresh_transcript_dependents(db, meeting, [segment], reconsider=True)
        wb._save(db, meeting)
    wb.archive_meeting(mid)
    wb.publish_index(mid)
    return {"resolved": True}


def invalidate_relisten_support(wb, db, meeting, previous):
    refs = {(s["id"], s["revision"]) for s in previous}
    if not refs:
        return previous
    affected = list(previous)
    for row in db.execute("""SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
            AND json_type(data,'$.relisten_support')='object'""", (meeting["id"] + ":", meeting["id"] + ";")):
        segment = json.loads(row[0])
        support = segment["relisten_support"]
        if (support["id"], support["revision"]) in refs and not segment.get("manually_corrected"):
            wb._replace_utterance(db, meeting, segment, "workbench", transcript_disputed=True)
            affected.append(segment)
    return affected
