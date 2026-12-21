"""Private, opt-in confirmed-speaker evidence on a stored risk-audit card.

Nothing here changes the audit evidence text or the ordinary stored card,
notifies the model, schedules checking, assigns responsibility, or externalizes
the linked identity. Render only onto the dedicated local owner presentation.
"""
from hashlib import sha256
import json
from typing import Literal

from pydantic import Field

from live.claim_audit import CLAIM_AUDIT_RECORD
from live.contracts import Contract
from live.speaker_attribution import AttributionReference, UNAVAILABLE, _get
from live.store import LiveError, require

BINDING = "wb_speaker_audit_binding"


class AuditBindingRequest(Contract):
    reference: AttributionReference
    expected_generation: int = Field(ge=0)
    expected_authorization_version: int = Field(ge=1)
    expected_attribution_version: int = Field(ge=1)
    expected_link_version: int = Field(ge=1)
    expected_binding_version: int = Field(ge=0)
    confirmed: Literal[True]


def _basis(item):
    stable = {key: value for key, value in item.items() if key not in
              {"disposition", "updated_at", "promoted_question_id"}}
    return sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _contains_source(item, reference):
    return any(ref.get("segment_id") == reference.segment_id and ref.get("revision") == reference.revision
               for ref in item.get("source_refs", ()))


def remove_meeting_audit_bindings(db, mid, project):
    db.execute("""DELETE FROM records WHERE kind=? AND id>=? AND id<?
              AND json_extract(data,'$.project_id')=?""", (BINDING, mid+":", mid+";", project))


class SpeakerAuditBinding:
    def __init__(self, evidence):
        self.evidence = evidence
        self.speaker = evidence.speaker
        self.wb = evidence.wb

    def _row(self, db, actor, meeting, grant, ref):
        rows = self.evidence._rows(db, actor, meeting, grant, refs=[ref])
        return rows[0] if len(rows) == 1 else None

    def bind(self, actor, mid, item_id, value):
        with self.wb.store.transaction() as db:
            meeting, grant = self.speaker._owner_grant(db, actor, mid)
            require(meeting["state"] == "ended", UNAVAILABLE, 404)
            doc = _get(db, CLAIM_AUDIT_RECORD, mid)
            require(doc, "风险审校结果不存在", 404)
            audit = meeting.get("claim_audit") or {}
            self.wb._validate_claim_audit_doc_generation(doc, audit, value.expected_generation)
            item = next((row for row in doc.get("items", ()) if row["id"] == item_id), None)
            require(item and item.get("disposition") != "promoted", "这条风险审校不能关联本机人物证据", 409)
            ref = value.reference
            require(_contains_source(item, ref), "只能关联该审校条目已有且当前的原话", 409)
            projected = self._row(db, actor, meeting, grant, ref)
            require(projected and (projected["authorization_version"], projected["attribution_version"],
                                    projected["link_version"]) == (value.expected_authorization_version,
                                    value.expected_attribution_version, value.expected_link_version),
                    "原话或人工确认的归属已变化", 409)
            key = mid + ":" + item_id
            old = _get(db, BINDING, key)
            require(not old or (old["project_id"] == meeting["project_id"] and old["owner_id"] == actor["id"]),
                    UNAVAILABLE, 404)
            require((old["binding_version"] if old else 0) == value.expected_binding_version,
                    "人物依据已更新，请刷新", 409)
            # The immutable quote/revision and its person link only. Display
            # spelling is deliberately not stored, and is not proof of role.
            binding = {"project_id": meeting["project_id"], "owner_id": actor["id"], "meeting_id": mid,
                       "item_id": item_id, "doc_generation": value.expected_generation, "item_basis": _basis(item),
                       "reference": ref.model_dump(), "authorization_version": grant["version"],
                       "link_version": projected["link_version"], "person_id": projected["person_id"],
                       "binding_version": value.expected_binding_version + 1}
            self.wb.store._put(db, BINDING, key, binding)
            return {"state": "bound_locally", "binding_version": binding["binding_version"]}

    def _check(self, db, actor, meeting, doc, item, binding):
        if binding["owner_id"] != actor["id"] or binding["project_id"] != meeting["project_id"]:
            return None
        if doc.get("generation") != binding["doc_generation"] or _basis(item) != binding["item_basis"]:
            return None
        try:
            bound_meeting, grant = self.speaker._owner_grant(db, actor, meeting["id"])
            self.wb._validate_claim_audit_doc_generation(doc, meeting.get("claim_audit") or {}, binding["doc_generation"])
            ref = AttributionReference.model_validate(binding["reference"])
            if grant["version"] != binding["authorization_version"] or not _contains_source(item, ref):
                return None
            row = self._row(db, actor, bound_meeting, grant, ref)
            if row and (row["person_id"], row["link_version"]) == (binding["person_id"], binding["link_version"]):
                return row
        except LiveError:
            return None
        return None

    def overlay(self, db, actor, meeting, doc, hydrated):
        """Use only for the current owner's local view, never on provider input."""
        if not doc:
            return hydrated
        try:
            self.speaker._meeting(db, actor, meeting["id"], "owner")
        except LiveError:
            return hydrated
        raw_by_id = {item["id"]: item for item in doc.get("items", ())}
        items = []
        for item in hydrated.get("items", ()):
            item_id = item["id"]
            row = _get(db, BINDING, meeting["id"] + ":" + item_id)
            if not row or row["owner_id"] != actor["id"] or row["project_id"] != meeting["project_id"]:
                items.append(item)
                continue
            confirmed = self._check(db, actor, meeting, doc, raw_by_id[item_id], row)
            # Never add preceding names, person IDs, copied business claims, or
            # a role relation (asker, commitment, owner) to the public card.
            annotation = {"state": "needs_review", "binding_version": row["binding_version"]}
            if confirmed:
                annotation.update(state="confirmed_source", display_name=confirmed["display_name"],
                                  reference=confirmed["reference"])
            items.append({**item, "local_speaker_evidence": annotation})
        return {**hydrated, "items": items}

    def guard_action(self, db, actor, meeting, doc, target_item, action):
        binding = _get(db, BINDING, meeting["id"] + ":" + target_item["id"])
        if not binding or binding["project_id"] != meeting["project_id"]:
            return
        require(action != "promote", "关联本机人物依据的条目不能转为查证或外发", 409,
                code="claim_audit_local_speaker_no_promote")
        require(self._check(db, actor, meeting, doc, target_item, binding),
                "人物依据已失效，请回到原话人工复核", 409, code="claim_audit_local_speaker_stale")
