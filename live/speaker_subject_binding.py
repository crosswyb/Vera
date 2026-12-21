"""Durable explicit voice-source identity, independent of editable display names."""
import json
import secrets

from live.store import require

BINDING = "wb_speaker_subject_binding"
_PROFILE = "wb_speaker_profile"
_PERSON = "wb_speaker_evidence_person"
_SAMPLE = "wb_speaker_profile_sample"


def _get(db, kind, key):
    row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def _write(db, wb, project, owner, mid, segment_id, *, person=None, profile=None, generation=None):
    new = {"project_id": project, "owner_id": owner, "meeting_id": mid, "segment_id": segment_id,
           "person_id": person, "profile_id": profile,
           "generation": generation or secrets.token_hex(16)}
    wb.store._put(db, BINDING, mid + ":" + segment_id, new)
    return new["generation"]


def _owned(row, owner):
    return row and row["owner_id"] == owner["id"] and row["project_id"] == owner["project_id"]


def current_voice_binding(db, owner, mid, segment_id, profile_id):
    row = _get(db, BINDING, mid + ":" + segment_id)
    return row["generation"] if _owned(row, owner) and profile_id and row["profile_id"] == profile_id else None


def bind_enrollment(db, wb, owner, mid, segment_id, profile_id):
    """Record the precise source->voice-profile decision in the enrollment transaction."""
    profile = _get(db, _PROFILE, profile_id)
    require(_owned(profile, owner) and profile["state"] == "available", "所选人物档案不可用", 409)
    existing = _get(db, BINDING, mid + ":" + segment_id)
    require(not existing or _owned(existing, owner), "人物关联不可用", 404)
    if existing and existing["profile_id"] == profile_id:
        return existing["generation"]
    person_id = existing["person_id"] if existing else None
    if existing:
        require(not existing["profile_id"], "原话已有不同档案关联，请先明确撤回并重新核对", 409)
    mapped = db.execute("""SELECT id FROM records WHERE kind=?
        AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?
        AND json_extract(data,'$.state')='active' AND json_extract(data,'$.profile_id')=? LIMIT 2""",
        (_PERSON, owner["project_id"], owner["id"], profile_id)).fetchall()
    require(len(mapped) <= 1, "所选档案有多个人物关联，暂不可用", 409)
    if mapped:
        explicitly_selected = mapped[0][0]
        require(person_id is None or person_id == explicitly_selected, "所选档案已经关联到其他人物", 409)
        person_id = explicitly_selected
    if person_id:
        person = _get(db, _PERSON, person_id)
        require(_owned(person, owner) and person["state"] == "active" and
                person["profile_id"] in {None, profile_id}, "所选人物或档案已变更", 409)
        if person["profile_id"] is None:
            # The owner explicitly selected both this already-linked source and
            # this vault profile. No display-name or voice-template comparison.
            person.update(profile_id=profile_id, version=person["version"] + 1)
            wb.store._put(db, _PERSON, person_id, person)
    return _write(db, wb, owner["project_id"], owner["id"], mid, segment_id,
                  person=person_id, profile=profile_id)


def _freeze_source(db, wb, project, mid, segment_id):
    profiles = getattr(wb, "speaker_profiles", None)
    rows = db.execute("""SELECT id,data FROM records WHERE kind=?
          AND json_extract(data,'$.meeting_id')=? AND json_extract(data,'$.project_id')=?
          AND json_extract(data,'$.source.segment_id')=?""", (_SAMPLE, mid, project, segment_id)).fetchall()
    if rows:
        require(profiles is not None, "暂时无法核对与撤回此录音样本", 409)
    for sample_id, data in rows:
        profiles._freeze(db, sample_id, json.loads(data))


def invalidate_source(db, wb, project_id, mid, segment_id):
    """In the originating edit transaction, not as best-effort cleanup afterward."""
    key = mid + ":" + segment_id
    old = _get(db, BINDING, key)
    if old:
        require(old["project_id"] == project_id, "人物关联不可用", 404)
        db.execute("DELETE FROM records WHERE kind=? AND id=?", (BINDING, key))
    _freeze_source(db, wb, project_id, mid, segment_id)


def bind_person(db, wb, owner, mid, segment_id, person_id, profile_id):
    """An explicit chosen person changes identity; a display-label edit does not."""
    existing = _get(db, BINDING, mid + ":" + segment_id)
    require(not existing or _owned(existing, owner), "人物关联不可用", 404)
    if existing and existing["person_id"] == person_id and existing["profile_id"] == profile_id:
        return existing["generation"]
    if (existing and not existing["person_id"] and profile_id
            and existing["profile_id"] == profile_id):
        # The explicit selection of the very same voice profile merely gives
        # an already verified source a stable (non-acoustic) person record.
        return _write(db, wb, owner["project_id"], owner["id"], mid, segment_id,
                      person=person_id, profile=profile_id, generation=existing["generation"])
    if existing:
        invalidate_source(db, wb, owner["project_id"], mid, segment_id)
    return _write(db, wb, owner["project_id"], owner["id"], mid, segment_id,
                  person=person_id, profile=profile_id)


def remove_meeting_bindings(db, project_id, mid):
    # Caller freezes samples in the same transaction before removing anchors.
    db.execute("""DELETE FROM records WHERE kind=? AND id>=? AND id<?
                  AND json_extract(data,'$.project_id')=?""", (BINDING, mid + ":", mid + ";", project_id))
