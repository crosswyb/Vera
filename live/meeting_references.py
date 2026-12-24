"""Owner-only local passages. No raw copies, archive files, model hooks or background jobs."""
import time
import unicodedata
from pathlib import Path

from live.reference_parser import MAX_DOCS_PER_MEETING, parse_reference_document
from live.store import LiveError, require, uid


def has_local_material(value):
    """Reject marked passages and legacy reference work before any external dispatch.

    The new reader never creates jobs; a restored or retried job may predate this boundary.
    Inspect provenance, never try to classify the words in a user's question.
    """
    if isinstance(value, (list, tuple)):
        return any(has_local_material(item) for item in value)
    if not isinstance(value, dict):
        return False
    if ("vault_lineage" in value or "vault_id" in value or "vault_context" in value or
            value.get("kind") in ("vault_passage", "vault_context", "vault_derived") or
            value.get("evidence_kind") in ("vault_passage", "vault_context", "vault_derived")):
        return True  # Only the isolated, freshly authorized vault sender can use these sources.
    if (value.get("kind") == "reference_doc" or value.get("evidence_kind") == "reference_doc"
            or value.get("anchor_kind") == "document"
            or str(value.get("doc_id", "")).startswith(("local-", "ref-"))
            or any(value.get(k) for k in ("reference_documents", "reference_chunks", "reference_titles",
                                          "document_evidence", "local_material_only"))):
        return True
    return any(has_local_material(v) for v in value.values() if isinstance(v, (dict, list, tuple)))


def remove_materials(db, mid, doc_id=None):
    # The document ID is the generation fence: reattaching always creates a new one.
    db.execute("PRAGMA secure_delete=ON")
    where, params = "meeting_id=?", (mid,)
    if doc_id is not None:
        where, params = "meeting_id=? AND doc_id=?", (mid, doc_id)
    db.execute("DELETE FROM wb_local_passage WHERE " + where, params)
    deleted = db.execute("DELETE FROM wb_local_material WHERE " + where, params)
    if deleted.rowcount:
        db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
    if doc_id is not None:
        require(deleted.rowcount == 1, "资料已移除或不属于本场会议", 404)


class MeetingReferences:
    def __init__(self, workbench):
        self.wb = workbench
        self.store = workbench.store

    def _owner(self, db, principal, mid):
        meeting = self.wb._meeting(db, principal, mid)
        self.store._acl(db, principal, meeting["project_id"], {"owner"})
        require(meeting["state"] in {"active", "ended"}, "本场会议暂不可用", 409)

    def list_for_meeting(self, principal, mid):
        with self.store.read_transaction() as db:
            self._owner(db, principal, mid)
            return [dict(row) for row in db.execute(
                "SELECT doc_id,file_name,chunk_count,extraction_note FROM wb_local_material WHERE meeting_id=? ORDER BY created_at",
                (mid,))]

    def attach(self, principal, mid, filename, raw):
        name = unicodedata.normalize("NFC", Path(filename or "").name.strip())
        require(0 < len(name) <= 180 and not any(ord(c) < 32 or c == "\\" for c in name),
                "请使用有效文件名", 400)
        with self.store.read_transaction() as db:
            self._owner(db, principal, mid)
            # A concurrent removal must not turn a duplicate in flight into
            # a new attachment. Check again on write for concurrent additions.
            existing = db.execute("SELECT 1 FROM wb_local_material WHERE meeting_id=? AND file_name=?",
                                  (mid, name)).fetchone()
            require(existing is None, "本场已有同名资料，请先移除或改名", 409)
        try:
            parsed = parse_reference_document(name, raw)
        except LiveError:
            raise
        except Exception:
            raise LiveError("无法读取此资料，请检查文件格式", 400) from None
        require(parsed.status == "ready" and parsed.chunks, parsed.warning or "未提取到可检索的文字", 422)
        require(len(parsed.chunks) <= 5000, "资料文字过多，请拆分导入", 413)
        doc_id = uid("local")
        with self.store.transaction() as db:
            self._owner(db, principal, mid)
            names = {r[0] for r in db.execute("SELECT file_name FROM wb_local_material WHERE meeting_id=?", (mid,))}
            require(name not in names, "本场已有同名资料，请先移除或改名", 409)
            require(len(names) < MAX_DOCS_PER_MEETING, f"本场最多添加 {MAX_DOCS_PER_MEETING} 份资料", 409)
            db.execute("""INSERT INTO wb_local_material
                       (doc_id,meeting_id,file_name,chunk_count,created_at,extraction_note) VALUES(?,?,?,?,?,?)""",
                       (doc_id, mid, name, len(parsed.chunks), time.time(), parsed.warning))
            db.executemany("INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)", (
                (mid, doc_id, c.chunk_id, c.chunk_index, c.locator_label, c.text) for c in parsed.chunks))
        return {"doc_id": doc_id, "file_name": name, "chunk_count": len(parsed.chunks),
                "extraction_note": parsed.warning}

    def search(self, principal, mid, query):
        require(isinstance(query, str) and 0 < len(query.strip()) <= 100 and "\x00" not in query,
                "请输入不超过 100 字的关键词", 400)
        query = query.strip()
        # SQLite trigrams index phrases of at least 3 characters. Short CJK words
        # use a literal scan and never become web queries or model prompts.
        if len(query) >= 3:
            match = "p.text MATCH ?"
            term = '"' + query.replace('"', '""') + '"'
        else:
            match, term = "instr(lower(p.text),lower(?))>0", query
        with self.store.read_transaction() as db:
            self._owner(db, principal, mid)
            searched = {row[0] for row in db.execute(
                "SELECT doc_id FROM wb_local_material WHERE meeting_id=?", (mid,))}
            hits = [dict(r) for r in db.execute(f"""
                SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                FROM wb_local_passage p JOIN wb_local_material d
                  ON p.doc_id=d.doc_id AND p.meeting_id=d.meeting_id
                WHERE p.meeting_id=? AND {match}
                ORDER BY d.created_at, p.ordinal LIMIT 31""", (mid, term))]
        # Filtering after LIMIT can discard every hit while another document
        # still matches. Reject the entire stale snapshot, including its count.
        current = self.list_for_meeting(principal, mid)
        require(searched == {d["doc_id"] for d in current}, "资料范围已变，请刷新后重新查找", 409)
        return {"hits": hits[:30], "more": len(hits) > 30, "references": current}

    def locate(self, principal, mid, doc_id, chunk_id):
        with self.store.read_transaction() as db:
            self._owner(db, principal, mid)
            row = db.execute("""SELECT ordinal FROM wb_local_passage
                WHERE meeting_id=? AND doc_id=? AND chunk_id=?""", (mid, doc_id, chunk_id)).fetchone()
            require(row is not None, "资料已移除或片段不存在", 404)
            chunks = [dict(r) for r in db.execute("""SELECT chunk_id, locator_label, text
                FROM wb_local_passage WHERE meeting_id=? AND doc_id=? AND ordinal BETWEEN ? AND ?
                ORDER BY ordinal""", (mid, doc_id, row[0] - 1, row[0] + 1))]
        require(any(d["doc_id"] == doc_id for d in self.list_for_meeting(principal, mid)), "资料已移除", 404)
        return {"chunks": chunks}

    def delete(self, principal, mid, doc_id):
        with self.store.transaction() as db:
            self._owner(db, principal, mid)
            remove_materials(db, mid, doc_id)
        # Logical removal is immediate; derived-index maintenance is separate.
        return {"deleted": True, "attachment_index_maintenance_pending": True}
