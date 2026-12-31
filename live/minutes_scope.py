"""Bind a full-transcript draft to one owner, meeting and model."""

from live.meeting_archive import final_segments
from live.minutes_document import has_document
from live.minutes_pipeline import stable
from live.workbench_contracts import has_consent_receipt


def restricted(wb, meeting):
    return (bool(meeting.get("started_without_live_text")) or wb._is_meeting_local_only_active(meeting)
            or wb._has_unapproved_local_only_segments(meeting))


def draft_scope(wb, db, meeting, owner, *, generation=None):
    if (meeting["state"] != "ended" or meeting.get("display_shared")
            or not has_consent_receipt(meeting) or not wb.capabilities.get("model_enabled")
            or not wb.capabilities.get("minutes_v2")):
        return None
    model = wb.provider_settings.current.model
    if not model.enabled or not model.configured:
        return None
    recipient = wb.meeting_ask._recipient(db, allow_write=False)
    if not recipient:
        return None
    summary = meeting.get("summary") or {}
    if generation is None:
        generation = summary.get("generation", 0)
    private = restricted(wb, meeting)
    info = meeting.get("local_only")
    active = wb._is_meeting_local_only_active(meeting)
    bound = wb.meeting_model_allowed(db, meeting)
    if active:
        if not (isinstance(info, dict) and info.get("verified") is True
                and info.get("state") == "local_only" and info.get("active") is True):
            return None
    elif not bound and not meeting.get("started_without_live_text"):
        # The user may have restored cloud audio alone. No historic text
        # becomes eligible by virtue of the audio grant.
        permissions = meeting.get("permissions") or {}
        if not (private and isinstance(info, dict) and info.get("has_resumed_from_local_only") and (
                (info.get("cloud_audio_resumed") and not info.get("text_model_resumed"))
                or (permissions.get("model") and permissions.get("model_recipient")
                    and permissions["model_recipient"] != recipient["recipient_id"]))):
            return None
    # A display receipt never grants another tool access. Bind even the normal
    # shortcut to this boot, model, ACL owner, meeting and presentation.
    fields = [wb.boot_id, meeting["project_id"], meeting["id"], owner, generation,
              meeting.get("authorization_generation"), meeting.get("permissions"),
              meeting.get("transcript_revision_epoch"), meeting.get("data_scope"),
              meeting.get("mode"),
              recipient["recipient_id"], wb.provider_settings.current.revision, private]
    result = {"recipient": f'{recipient["name"]} · {recipient["base_url"]}', "restricted": private}
    if private:
        source = final_segments(wb, db, meeting, include_disputed=True)
        # Replaying the same successful native receipt only changes timestamps.
        policy = {k: v for k, v in (info or {}).items() if k not in {"verified_at", "receipt"}}
        fields.extend([policy, [(s["id"], s["revision"], s["text"], s.get("transcript_disputed"))
                              for s in source]])
        result["total"] = len(source)
    result["version"] = stable(fields)
    return result


def valid_choice(scope, choice, version):
    if not scope or version != scope["version"]:
        return False
    if not scope["restricted"]:
        return choice == "direct"
    return choice == "all" and scope["total"] > 0


def automatic_grant(wb, db, meeting):
    from live.post_minutes import authorized
    owner = meeting["post_minutes"]["owner"]
    if not authorized(wb, db, meeting, owner) or has_document(db, meeting):
        return None
    scope = draft_scope(wb, db, meeting, owner)
    if not scope:
        return None
    grant = {"choice": "direct", "version": scope["version"]}
    if scope["restricted"]:
        grant.update(choice="all", private=True, recipient=scope["recipient"])
    return grant


def current(wb, db, meeting, claimed=None):
    from live.post_minutes import authorized
    summary = meeting["summary"]
    grant = summary["draft_grant"]
    trigger = summary.get("attempt", {}).get("trigger")
    if (summary.get("state") not in ("pending", "running") or not summary.get("minutes_v2_requested")
            or summary.get("minutes_mode") != "draft" or not summary.get("requested_by")
            or trigger not in {"manual", "automatic"}
            or (trigger == "automatic" and (not authorized(wb, db, meeting, summary["requested_by"])
                                            or has_document(db, meeting)))
            or (claimed and claimed.get("summary", {}).get("draft_grant") != grant)):
        return False
    scope = draft_scope(wb, db, meeting, summary["requested_by"], generation=summary["generation"] - 1)
    return valid_choice(scope, grant["choice"], grant["version"])
