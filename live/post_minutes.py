"""Explicit, revocable full-transcript preference, independent of live channels."""

import json
import secrets
import time

from live.store import require


def read(db, project, owner):
    row = db.execute("SELECT data FROM records WHERE kind='wb_post_minutes' AND id=?",
                     (f"{project}:{owner}",)).fetchone()
    return json.loads(row[0]) if row else {}


def preference(wb, saved, previous, owner):
    target = wb.capabilities.get("model_consent") if wb.capabilities.get("model_enabled") else None
    recipient = target["recipient_id"] if target else None
    # Never infer permission from an old live-mode switch. Its saved off
    # value only changes the initial position of the visible checkbox.
    changed = bool(saved.get("enabled") and (
        saved.get("owner") != owner or saved.get("recipient") != recipient))
    return {
        "version": saved.get("version", "initial"),
        "configured": bool(saved),
        "changed": changed,
        "enabled": bool(saved.get("enabled") and not changed and recipient),
        "suggested": not saved and (not previous or (bool(previous.get("model"))
                                    and previous.get("auto_summary") is not False)),
        "recipient": recipient, "name": target["name"] if target else "",
        "base_url": target["base_url"] if target else "",
        "updated_at": saved.get("updated_at"),
    }


def save(wb, db, principal, choice):
    project = principal["project_id"]
    wb.store._acl(db, principal, project, {"owner"})
    saved = read(db, project, principal["id"])
    require(choice.version == saved.get("version", "initial"), "会后纪要设置已变化，请刷新后重试", 409)
    if choice.enabled:
        recipient = wb.meeting_ask._recipient(db, allow_write=False)
        require(wb.capabilities.get("minutes_v2") and wb.capabilities.get("model_enabled")
                and recipient and choice.recipient == recipient["recipient_id"],
                "文字模型已变化，请刷新后核对会后纪要设置", 409)
    record = {"owner": principal["id"], "enabled": choice.enabled,
              "recipient": choice.recipient if choice.enabled else None}
    if not all(saved.get(k) == v for k, v in record.items()):
        saved = dict(record, version=secrets.token_hex(16), updated_at=time.time())
        wb.store._put(db, "wb_post_minutes", f"{project}:{principal['id']}", saved)
        wb.meeting_ask.invalidate_meeting_mode_cache()
        wb.store.notify_after_commit(db, wb.meeting_ask.invalidate_meeting_mode_cache)
    return saved


def authorized(wb, db, meeting, owner):
    frozen = meeting.get("post_minutes") or {}
    if (not frozen.get("enabled") or frozen.get("owner") != owner
            or meeting.get("data_scope") != "real" or meeting.get("input_kind") != "live"
            or meeting.get("mode") != "live" or not wb.capabilities.get("model_enabled")
            or not wb.capabilities.get("minutes_v2") or frozen != read(db, meeting["project_id"], owner)):
        return False
    recipient = wb.meeting_ask._recipient(db, allow_write=False)
    return bool(recipient and frozen.get("recipient") == recipient["recipient_id"])


def stop_basis(wb, meeting, segments):
    from live.minutes_pipeline import stable
    return stable([wb.boot_id, meeting["id"], meeting.get("authorization_generation"),
                   meeting.get("permissions"), meeting.get("transcript_revision_epoch"),
                   [(s["id"], s["revision"], s["text"], s.get("transcript_disputed")) for s in segments]])


def consume_stop(wb, db, meeting, verified):
    """Allow the pending native acknowledgement to complete End once, in this boot only."""
    from live.meeting_archive import final_segments, transcript_fingerprint
    from live.minutes_scope import automatic_grant
    waiting = meeting.pop("post_minutes_wait", None)
    summary = meeting.get("summary") or {}
    if (not waiting or not verified or summary.get("state") != "local_only"
            or not 0 <= time.time() - meeting["ended_at"] <= 3):
        return
    source = final_segments(wb, db, meeting, include_disputed=True)
    if waiting != stop_basis(wb, meeting, source):
        return
    grant = automatic_grant(wb, db, meeting)
    if grant:
        summary["generation"] += 1
        fingerprint = transcript_fingerprint([s for s in source if not s.get("transcript_disputed")])
        wb._queue_summary(db, meeting, fingerprint, grant=grant)
        wb.store.notify_after_commit(db, wb._notify_work)
