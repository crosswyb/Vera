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
from live.speaker_restore_fence import speaker_state_current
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


def retire_audit_for_replacement(wb, db, meeting, generation):
    """A former card stays blocked during or after a failed rerun.

    Advance the independently fenced speaker record in the same transaction
    that starts a replacement. Restoring only the old audit/database can't
    then reactivate its former private identity annotation.
    """
    if not speaker_state_current(wb.store, db):
        return
    mid = meeting["id"]
    bindings = db.execute("""SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?
               AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.doc_generation')=?
               AND coalesce(json_extract(data,'$.retired'),0)=0""",
               (BINDING, mid + ":", mid + ";", meeting["project_id"], generation)).fetchall()
    for key, raw in bindings:
        row = json.loads(raw)
        row.update(retired=True, binding_version=row["binding_version"] + 1)
        wb.store._put(db, BINDING, key, row)


def audit_binding_for(db, meeting, doc, item_id):
    row = _get(db, BINDING, meeting["id"] + ":" + item_id)
    # A subsequent generation can reuse an ID; it cannot inherit this annotation.
    return row if row and (row.get("project_id"), row.get("doc_generation")) == (
        meeting["project_id"], doc.get("generation")) else None


def audit_bindings_for_meeting(db, meeting, doc):
    """Range-scan all current-generation speaker bindings for one meeting in a single SQL query."""
    mid = meeting["id"]
    project = meeting["project_id"]
    generation = doc.get("generation")
    prefix = mid + ":"
    rows = db.execute(
        "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
        (BINDING, prefix, mid + ";"),
    ).fetchall()
    bindings = {}
    for key, raw in rows:
        row = json.loads(raw)
        if (row.get("project_id"), row.get("doc_generation")) == (project, generation):
            bindings[key[len(prefix):]] = row
    return bindings


def audit_binding_action_guard(db, actor, meeting, doc, item, action, *, expected=None, service=None):
    binding = audit_binding_for(db, meeting, doc, item["id"])
    if not binding:
        return
    require(action != "promote", "关联本机人物依据的条目不能转为查证或外发", 409,
            code="claim_audit_local_speaker_no_promote")
    require(service and binding["binding_version"] == expected,
            "本机人物依据需要刷新并重新核对", 409, code="claim_audit_local_speaker_stale")
    service.guard_action(db, actor, meeting, doc, item, action)


def neutral_audit_projection(db, actor, meeting, doc, hydrated, *, service=None):
    if not doc:
        return hydrated
    bindings = audit_bindings_for_meeting(db, meeting, doc)
    if not bindings:
        return hydrated
    source = {item["id"]: item for item in doc.get("items", ())}
    checked = {}
    if service is not None:
        pairs = [
            (item["id"], source[item["id"]], bindings[item["id"]])
            for item in hydrated["items"]
            if item["id"] in bindings and item["id"] in source
        ]
        if pairs:
            checked = service._check_batch(db, actor, meeting, doc, pairs)
    items = []
    for item in hydrated["items"]:
        row = bindings.get(item["id"])
        if row:
            state = "bound_locally" if item["id"] in checked else "needs_review"
            item = {**item, "local_speaker_evidence": {"state": state, "binding_version": row["binding_version"]}}
        items.append(item)
    return {**hydrated, "items": items}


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
            prior_version = old["binding_version"] if old and old["doc_generation"] == value.expected_generation else 0
            require(prior_version == value.expected_binding_version,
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

    def details(self, actor, mid, item_id):
        """Reveal confirmed names only from an explicit, owner-local read."""
        with self.wb.store.read_transaction() as db:
            meeting = self.speaker._meeting(db, actor, mid, "owner")
            doc = _get(db, CLAIM_AUDIT_RECORD, mid)
            item = next((i for i in (doc or {}).get("items", ()) if i["id"] == item_id), None)
            require(item is not None, "风险审校条目不存在", 404)
            row = audit_binding_for(db, meeting, doc, item_id)
            bound = None
            if row:
                require(row["owner_id"] == actor["id"], UNAVAILABLE, 404)
                current = self._check(db, actor, meeting, doc, item, row)
                bound = {"state": "needs_review", "binding_version": row["binding_version"]}
                if current:
                    bound.update(state="confirmed_source", display_name=current["display_name"],
                                 reference=current["reference"])
            candidates = []
            try:
                _, grant = self.speaker._owner_grant(db, actor, mid)
                self.wb._validate_claim_audit_doc_generation(doc, meeting.get("claim_audit") or {}, doc["generation"])
                if item.get("disposition") != "promoted":
                    refs = [AttributionReference(segment_id=ref["segment_id"], revision=ref["revision"])
                            for ref in item.get("source_refs", ())]
                    for ref in refs:
                        if evidence := self._row(db, actor, meeting, grant, ref):
                            candidates.append({key: evidence[key] for key in ("display_name", "reference",
                                "authorization_version", "attribution_version", "link_version")})
            except LiveError:
                pass
            return {"generation": doc["generation"], "binding": bound, "candidates": candidates}

    def _check(self, db, actor, meeting, doc, item, binding):
        if (binding.get("retired") or binding["owner_id"] != actor["id"]
                or binding["project_id"] != meeting["project_id"]):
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

    def _check_batch(self, db, actor, meeting, doc, item_binding_pairs):
        """Batch-verify multiple bindings for one meeting with a single owner-grant & chunked _rows scan."""
        doc_gen = doc.get("generation")
        eligible = []
        for item_id, item, binding in item_binding_pairs:
            if (binding.get("retired") or binding["owner_id"] != actor["id"]
                    or binding["project_id"] != meeting["project_id"]):
                continue
            if doc_gen != binding["doc_generation"] or _basis(item) != binding["item_basis"]:
                continue
            eligible.append((item_id, item, binding))
        if not eligible:
            return {}
        try:
            bound_meeting, grant = self.speaker._owner_grant(db, actor, meeting["id"])
            self.wb._validate_claim_audit_doc_generation(doc, meeting.get("claim_audit") or {}, doc_gen)
        except LiveError:
            return {}
        by_ref_candidates = []
        unique_refs = {}
        for item_id, item, binding in eligible:
            try:
                ref = AttributionReference.model_validate(binding["reference"])
            except Exception:
                continue
            if grant["version"] != binding["authorization_version"] or not _contains_source(item, ref):
                continue
            ref_key = (ref.segment_id, ref.revision)
            unique_refs.setdefault(ref_key, ref)
            by_ref_candidates.append((item_id, binding, ref_key))
        if not by_ref_candidates:
            return {}
        ref_list = list(unique_refs.values())
        rows_by_ref = {}
        row_counts = {}
        try:
            for offset in range(0, len(ref_list), 400):
                chunk = ref_list[offset:offset + 400]
                for row in self.evidence._rows(db, actor, bound_meeting, grant, refs=chunk):
                    rkey = (row["reference"]["segment_id"], row["reference"]["revision"])
                    row_counts[rkey] = row_counts.get(rkey, 0) + 1
                    rows_by_ref[rkey] = row
        except LiveError:
            return {}
        verified = {}
        for item_id, binding, ref_key in by_ref_candidates:
            if row_counts.get(ref_key) == 1:
                row = rows_by_ref[ref_key]
                if (row["person_id"], row["link_version"]) == (binding["person_id"], binding["link_version"]):
                    verified[item_id] = row
        return verified

    def overlay(self, db, actor, meeting, doc, hydrated):
        """Use only for the current owner's local view, never on provider input."""
        if not doc:
            return hydrated
        try:
            self.speaker._meeting(db, actor, meeting["id"], "owner")
        except LiveError:
            return hydrated
        bindings = audit_bindings_for_meeting(db, meeting, doc)
        if not bindings:
            return hydrated
        raw_by_id = {item["id"]: item for item in doc.get("items", ())}
        pairs = []
        for item in hydrated.get("items", ()):
            item_id = item["id"]
            row = bindings.get(item_id)
            if row and row["owner_id"] == actor["id"] and row["project_id"] == meeting["project_id"] and item_id in raw_by_id:
                pairs.append((item_id, raw_by_id[item_id], row))
        checked = self._check_batch(db, actor, meeting, doc, pairs) if pairs else {}
        items = []
        for item in hydrated.get("items", ()):
            item_id = item["id"]
            row = bindings.get(item_id)
            if not row or row["owner_id"] != actor["id"] or row["project_id"] != meeting["project_id"]:
                items.append(item)
                continue
            confirmed = checked.get(item_id)
            # Never add preceding names, person IDs, copied business claims, or
            # a role relation (asker, commitment, owner) to the public card.
            annotation = {"state": "needs_review", "binding_version": row["binding_version"]}
            if confirmed:
                annotation.update(state="confirmed_source", display_name=confirmed["display_name"],
                                  reference=confirmed["reference"])
            items.append({**item, "local_speaker_evidence": annotation})
        return {**hydrated, "items": items}

    def guard_action(self, db, actor, meeting, doc, target_item, action):
        binding = audit_binding_for(db, meeting, doc, target_item["id"])
        if not binding:
            return
        require(action != "promote", "关联本机人物依据的条目不能转为查证或外发", 409,
                code="claim_audit_local_speaker_no_promote")
        require(self._check(db, actor, meeting, doc, target_item, binding),
                "人物依据已失效，请回到原话人工复核", 409, code="claim_audit_local_speaker_stale")
