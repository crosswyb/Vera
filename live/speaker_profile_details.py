"""Owner-only directory metadata for the explicitly synthetic speaker QA feature.

A voice enrollment, local directory identity, and permission to view the
original audio are separate. No filename, template, quote, or provider route
is part of this view.
"""
from typing import Literal
import unicodedata

from pydantic import Field, model_validator

from live.contracts import Contract
from live.speaker_attribution import AttributionReference
from live.store import LiveError, require

VISIBLE_SOURCE_LIMIT = 20


class SpeakerProfileIdentity(Contract):
    expected_identity_version: int = Field(ge=0)
    confirmed: Literal[True]
    display_name: str | None = Field(max_length=40)
    alias: str | None = Field(default=None, max_length=40)
    organization: str | None = Field(default=None, max_length=60)
    is_self: bool = False

    @model_validator(mode="after")
    def valid_local_identity(self):
        for field in ("display_name", "alias", "organization"):
            value = getattr(self, field)
            if value is not None:
                if not value.strip() or any(unicodedata.category(ch).startswith("C") for ch in value):
                    raise ValueError("invalid local identity label")
                setattr(self, field, value.strip())
        if self.display_name is None and (self.alias or self.organization or self.is_self):
            raise ValueError("clearing identity cannot keep personal fields")
        return self


def profile_identity(profile):
    row = profile.get("identity") or {"version": 0}
    return row if row.get("display_name") else None


def update_profile_identity(store, db, kind, pid, profile, change):
    old = profile.get("identity") or {"version": 0}
    require(old["version"] == change.expected_identity_version, "档案称呼已变更，请重新核对", 409)
    require(profile["state"] != "forgotten" or change.display_name is None,
            "已忘记的声音档案不能改成其他人物", 409)
    profile["identity"] = {"version": old["version"] + 1, "display_name": change.display_name,
                           "alias": change.alias, "organization": change.organization, "is_self": change.is_self}
    store._put(db, kind, pid, profile)


def project_profile_details(service, db, owner, profile, samples, *, verified_samples=None):
    labels, meetings, active, expiries = set(), set(), 0, []
    reviewed, cleaning = [], []
    if verified_samples is None:
        batch_verify = getattr(service, "_verify_samples_batch", None)
        if batch_verify is not None:
            verified_samples = batch_verify(db, samples)
    for sid, sample in samples:
        state = sample["state"]
        item = {"sample_id": sid, "sample_version": sample["version"], "state": state,
                "expires_at": None, "purposes": [], "source": None}
        if verified_samples is not None:
            verified = verified_samples.get(sid) if state not in {"removed", "cleanup_pending"} else None
            if verified is not None:
                basis = sample["source"]
                ref = AttributionReference(segment_id=basis["segment_id"], revision=basis["revision"])
                labels.add(verified["display_name"])
                meetings.add(basis["meeting_id"])
                live_until = sample["consent"]["expires_at"]
                expiries.append(live_until)
                active += state == "active"
                start, end = basis["source_range"]
                item.update(expires_at=live_until, purposes=sample["consent"]["purposes"],
                            source={"meeting_id": basis["meeting_id"], "reference": ref.model_dump(),
                                    "start_ms": start, "end_ms": end})
                reviewed.append(item)
            elif state != "removed":
                cleaning.append(item)  # only opaque handle to revoke, never stale source data
        elif state not in {"removed", "cleanup_pending"} and service._source_current(db, sample):
            basis = sample["source"]
            ref = AttributionReference(segment_id=basis["segment_id"], revision=basis["revision"])
            try:
                meeting, grant = service.speaker._owner_grant(db, owner, basis["meeting_id"])
                verified = service.speaker._edit_basis(db, owner, meeting, grant, [ref])[0]
                require(verified["state"] == "confirmed", "当前未确认来源", 409)
            except LiveError:
                cleaning.append(item)
                continue
            labels.add(verified["display_name"])
            meetings.add(basis["meeting_id"])
            live_until = sample["consent"]["expires_at"]
            expiries.append(live_until)
            active += state == "active"
            start, end = basis["source_range"]
            item.update(expires_at=live_until, purposes=sample["consent"]["purposes"],
                        source={"meeting_id": basis["meeting_id"], "reference": ref.model_dump(),
                                "start_ms": start, "end_ms": end})
            reviewed.append(item)
        elif state != "removed":
            cleaning.append(item)  # only opaque handle to revoke, never stale source data
    local = profile_identity(profile)
    name = local["display_name"] if local else (next(iter(labels)) if len(labels) == 1 else None)
    rows = reviewed + cleaning
    return {"display_name": name, "identity_version": (profile.get("identity") or {}).get("version", 0),
            "source_meeting_count": len(meetings), "current_valid_sample_count": active,
            "next_expiry": min(expiries) if expiries else None,
            "identity": local, "sources": rows[:VISIBLE_SOURCE_LIMIT], "sources_partial": len(rows) > VISIBLE_SOURCE_LIMIT}
