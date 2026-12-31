"""Owner document and its optional copy in the existing meeting folder.

The text in SQLite is authoritative. A file edited outside Vera is never
ingested, overwritten, or used as input to a later vault write.
"""

import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from live.artifact_writer import digest
from live.minutes_restore import check_current
from live.obsidian_render import draft_body, text
from live.recording_archive import same_persisted_dir_inode
from live.store import LiveError, require
from live.transcript_reading_archive import _coverage_incomplete, _fingerprint, _publish_no_clobber


_STEM = "03-会议纪要-正文"
_NAME = re.compile(re.escape(_STEM) + r"(?:-v[0-9]+)?\.md")


def document_owner(meeting, owner):
    # A legacy client only knows the ordinary account key. Keep one-shot
    # drafts out of its sync and memory queries, including after an edit.
    isolated = meeting.get("private_draft") or meeting.get("private_suggestion")
    return f"local-draft:{owner}" if owner and isolated else owner


def set_document_privacy(db, meeting, owner, *, current, suggestion):
    """Move the single row atomically. Never leave an obsolete visible copy."""
    old = document_owner(meeting, owner)
    for flag, enabled in (("private_draft", current), ("private_suggestion", suggestion)):
        if enabled:
            meeting[flag] = True
        else:
            meeting.pop(flag, None)
    key = document_owner(meeting, owner)
    if key != old:
        db.execute("UPDATE wb_minutes_draft SET owner=? WHERE project=? AND mid=? AND owner=?",
                   (key, meeting["project_id"], meeting["id"], old))


def document_revision(db, meeting, owner=None):
    """Older drafts predate the revision hint in the meeting summary."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_draft'").fetchone():
        return None
    owner = document_owner(meeting, owner)
    row = db.execute(
        "SELECT rev FROM wb_minutes_draft WHERE project=? AND mid=? AND (? IS NULL OR owner=?) LIMIT 1",
        (meeting["project_id"], meeting["id"], owner, owner),
    ).fetchone()
    return row[0] if row else None


def has_document(db, meeting, owner=None):
    return document_revision(db, meeting, owner) is not None


def _render(meeting, document):
    lines = ["# " + text(meeting["title"]) + " · 会议纪要", "",
             "> 本机修订稿" if document["manual"] else "> 自动整理，未经逐条核对"]
    if document["stale"]:
        lines.append("> 转写已更新，以下为之前的版本。")
    if _coverage_incomplete(meeting):
        lines.append("> 转写有缺失，仅覆盖已保存的发言。")
    lines.extend(("", draft_body(document["markdown"]), ""))
    return "\n".join(lines)


def _registered_name(meeting, record):
    path = Path(record["path"])
    require(path.parent == Path(meeting["directory"]) and _NAME.fullmatch(path.name),
            "无法核对本场纪要的文件名。", 409)
    return path.name


def _matches(folder, name, content, wanted):
    info = os.stat(name, dir_fd=folder.fd, follow_symlinks=False)
    return (stat.S_ISREG(info.st_mode) and info.st_size == len(content.encode("utf-8"))
            and _fingerprint(folder, name) == wanted)


def plan_document(wb, db, meeting, document, *, archive):
    """Record intent with the edit. A failed commit cannot leave a public note."""
    check_current(wb.store, db)
    files = meeting.setdefault("base_files", {})
    summary = meeting["summary"]
    summary["document_revision"] = document["revision"]
    summary["document_epoch"] = meeting.get("transcript_revision_epoch", 0)
    if not archive:
        # A legacy in-app edit did not grant a local file write.
        files.pop("minutes_document", None)
        return {"state": "local_only"}
    require(not document["stale"] and meeting["state"] == "ended", "转写已更新，未另存旧稿。", 409)
    content = _render(meeting, document)
    wanted = digest(content)
    previous = files.get("minutes_document") or {}
    record = {"state": "save_failed", "hash": wanted, "updated_at": time.time()}
    files["minutes_document"] = record
    try:
        with wb._bound_reading_directory(db, meeting, wb.writer_for(meeting)) as folder:
            # Like the reading HTML archive, a committed plan survives loss
            # of the final receipt. Never adopt an unrelated pre-existing file.
            if previous.get("hash") == wanted and previous.get("path"):
                require(same_persisted_dir_inode(previous.get("directory_id"), folder.identity()),
                        "会议文件夹已变化。", 409)
                name = _registered_name(meeting, previous)
                if folder.contains_entry(name) and _matches(folder, name, content, wanted):
                    record.update(previous, state="saved")
                    record.pop("stage", None)
                    record.pop("error", None)
                    return record
            start = (previous.get("version") or 0) + 1
            for version in range(start, start + 256):
                name = _STEM + ("" if version == 1 else f"-v{version}") + ".md"
                if not folder.contains_entry(name) and folder.still_named():
                    record.update(state="pending", path=meeting["directory"] + "/" + name,
                                  directory_id=folder.identity(), version=version,
                                  stage=f".zsjh-reading-{uuid4().hex}.tmp")
                    break
    except (OSError, LiveError, ValueError):
        pass
    return record


def publish_document(wb, principal, mid, plan):
    """Only a fresh owner, accepted text and the recorded directory may publish."""
    if plan["state"] != "pending":
        return plan["state"]
    from live.minutes_service import read_draft

    try:
        with wb.store.transaction() as db:
            meeting = wb._meeting(db, principal, mid, True)
            wb.store._acl(db, principal, meeting["project_id"], {"owner"})
            record = meeting.get("base_files", {}).get("minutes_document")
            if meeting["state"] != "ended" or record != plan:
                return "local_only"
            draft = read_draft(wb, db, meeting, principal["id"])
            require(draft and not draft["stale"], "纪要依据已变化。", 409)
            content = _render(meeting, draft)
            require(digest(content) == record["hash"], "当前稿已变化。", 409)
            try:
                name = _registered_name(meeting, record)
                writer = wb.writer_for(meeting)
                with wb._bound_reading_directory(db, meeting, writer) as folder:
                    require(same_persisted_dir_inode(record["directory_id"], folder.identity()),
                            "会议文件夹已变化。", 409)
                    _publish_no_clobber(writer, folder, name, record["stage"], content, record["hash"])
                    os.fsync(folder.fd)
                    require(_matches(folder, name, content, record["hash"]) and folder.still_named(),
                            "无法确认本场纪要已写入。", 409)
                record.update(state="saved")
                record.pop("stage")
            except (OSError, LiveError, ValueError):
                record.update(state="save_failed", error="纪要已保存在 Vera，未能写入本机会议目录。")
            attempt = meeting["summary"].get("attempt") or {}
            if attempt.get("file_state") == "pending":
                attempt["file_state"] = record["state"]
            wb._event(db, meeting, "minutes.document_archive", {"state": record["state"]})
            wb._save(db, meeting)
            return record["state"]
    except (OSError, LiveError, ValueError, sqlite3.Error):
        # The edit is already durable. Do not make a model call retryable.
        return "save_failed"


def document_file(wb, db, meeting, document):
    content = _render(meeting, document)
    payload = {"content": content, "state": "local_only", "basis_stale": document["stale"],
               "filename": _STEM + ".md"}
    record = (meeting.get("base_files") or {}).get("minutes_document")
    if not record:
        return payload
    if record.get("state") in {"save_failed", "pending"}:
        return {**payload, "state": "save_failed"}
    if record.get("state") == "outdated":
        return {**payload, "state": "outdated"}
    if document["stale"] or record.get("hash") != digest(content):
        return payload
    try:
        name = _registered_name(meeting, record)
        with wb._bound_reading_directory(db, meeting, wb.writer_for(meeting)) as folder:
            require(same_persisted_dir_inode(record.get("directory_id"), folder.identity()),
                    "会议文件夹已变化。", 409)
            current = _matches(folder, name, content, record["hash"])
            require(folder.still_named(), "无法核对本场会议文件夹。", 409)
            return {**payload, "filename": name, "path": str(folder.path / name),
                    "state": "saved" if current else "external_edit"}
    except (OSError, LiveError, ValueError):
        return {**payload, "state": "unavailable"}
