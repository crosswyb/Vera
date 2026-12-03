"""Build a reading list from current, source-checked memory and index it by meeting."""


def _active_sources(entry, meeting_titles):
    result = []
    for source in entry.get("sources") or ():
        if isinstance(source, dict):
            meeting_id = source.get("meeting_id")
            if meeting_id in meeting_titles and meeting_id not in result:
                result.append(meeting_id)
    return result


def _audit_title(entry):
    parts = list(dict.fromkeys(filter(None, (entry.get("subject"), entry.get("key")))))
    return " · ".join(parts) if parts else "未命名记忆"


def build_memory_overview(entries, meetings):
    """Only current, usable memory belongs in the overview."""
    meeting_titles = {meeting["meeting_id"]: meeting["title"] for meeting in meetings}
    paragraphs, topics, by_meeting = [], {}, {}
    latest = None

    for entry in entries:
        status = entry.get("status")
        text = entry.get("text")
        if status not in {"ready", "pending", "conflict"} or not text:
            continue

        sources = _active_sources(entry, meeting_titles)
        manual = entry.get("origin") == "manual"
        if not sources and not manual:
            continue

        for meeting_id in sources:
            by_meeting.setdefault(meeting_id, []).append(entry["id"])
        if status != "ready" or not entry.get("qualified"):
            continue
        scoped_to = meeting_titles.get(entry.get("meeting_id"))
        label = dict.fromkeys(filter(None, (
            entry.get("subject"), entry.get("key"), entry.get("scope"))))
        paragraph = {
            "text": text,
            "scope_label": " · ".join((*label, f"仅限 {scoped_to}") if scoped_to else label),
        }
        if entry.get("previous_learning"):
            paragraph["scope_label"] = " · ".join(filter(None, (paragraph["scope_label"], "上次整理")))
        paragraphs.append(paragraph)
        group = tuple(entry.get(field) for field in ("kind", "subject", "key", "scope", "meeting_id"))
        if not entry.get("subject") or not entry.get("key"):
            group += (entry["id"],)
        topic = topics.setdefault(
            group, {"id": entry["id"], "kind": entry.get("kind") or "", "title": _audit_title(entry), "claims": []})
        topic["claims"].append({**paragraph, "entry_id": entry["id"], "version": entry.get("version")})
        stamp = entry["updated_at"]
        latest = stamp if latest is None else max(latest, stamp)

    return {
        "paragraphs": paragraphs,
        "topics": list(topics.values()),
        "meetings": [
            {"meeting_id": mid, "title": title, "count": len(by_meeting[mid]), "entries": by_meeting[mid]}
            for mid, title in meeting_titles.items() if mid in by_meeting
        ],
        "updated_at": 0 if latest is None else latest,
    }
