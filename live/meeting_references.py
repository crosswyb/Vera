"""Owner-only local passages. No raw copies, archive files, model hooks or background jobs."""
import sqlite3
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


_PASSAGE_META_DDL = """CREATE TABLE IF NOT EXISTS wb_local_passage_meta(
    passage_rowid INTEGER PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    locator_label TEXT NOT NULL,
    text TEXT NOT NULL
)"""
_PASSAGE_META_IDX_CHUNK = """CREATE INDEX IF NOT EXISTS idx_wb_local_passage_meta_chunk
    ON wb_local_passage_meta(meeting_id, doc_id, chunk_id)"""
_PASSAGE_META_IDX_ORD = """CREATE INDEX IF NOT EXISTS idx_wb_local_passage_meta_ord
    ON wb_local_passage_meta(meeting_id, doc_id, ordinal)"""
_PASSAGE_META_INDEXES = {
    "idx_wb_local_passage_meta_chunk",
    "idx_wb_local_passage_meta_ord",
}
_PASSAGE_META_DIRTY_DDL = """CREATE TABLE IF NOT EXISTS wb_local_passage_meta_dirty(
    id INTEGER PRIMARY KEY CHECK(id=1),
    dirty INTEGER NOT NULL
)"""
_PASSAGE_META_TRG_DEL = """CREATE TRIGGER IF NOT EXISTS trg_wb_local_mat_del_meta
    AFTER DELETE ON wb_local_material
    BEGIN
        DELETE FROM wb_local_passage_meta
         WHERE meeting_id=OLD.meeting_id AND doc_id=OLD.doc_id;
        INSERT INTO wb_local_passage_meta_dirty(id, dirty) VALUES (1, 1)
          ON CONFLICT(id) DO UPDATE SET dirty=1;
    END"""
_PASSAGE_META_TRG_INS = """CREATE TRIGGER IF NOT EXISTS trg_wb_local_mat_ins_dirty
    AFTER INSERT ON wb_local_material
    BEGIN
        INSERT INTO wb_local_passage_meta_dirty(id, dirty) VALUES (1, 1)
          ON CONFLICT(id) DO UPDATE SET dirty=1;
    END"""
_PASSAGE_META_TRIGGERS = {
    "trg_wb_local_mat_del_meta",
    "trg_wb_local_mat_ins_dirty",
}


def _has_passage_meta_table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage_meta'"
    ).fetchone() is not None


def _is_passage_meta_dirty(db):
    try:
        row = db.execute("SELECT dirty FROM wb_local_passage_meta_dirty WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return True
    return row is None or row[0] != 0


def _passage_meta_stats_match(db):
    fts_stat = db.execute(
        "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(rowid), 0) FROM wb_local_passage"
    ).fetchone()
    meta_stat = db.execute(
        "SELECT COUNT(*), COALESCE(MAX(passage_rowid), 0), COALESCE(SUM(passage_rowid), 0) FROM wb_local_passage_meta"
    ).fetchone()
    if tuple(fts_stat) != tuple(meta_stat):
        return False
    fts_docs = db.execute(
        "SELECT meeting_id, doc_id, COUNT(*) FROM wb_local_passage GROUP BY meeting_id, doc_id ORDER BY meeting_id, doc_id"
    ).fetchall()
    meta_docs = db.execute(
        "SELECT meeting_id, doc_id, COUNT(*) FROM wb_local_passage_meta GROUP BY meeting_id, doc_id ORDER BY meeting_id, doc_id"
    ).fetchall()
    return [tuple(r) for r in fts_docs] == [tuple(r) for r in meta_docs]


def _passage_meta_synced(db):
    if not _has_passage_meta_table(db):
        return False
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage_meta_dirty'"
    ).fetchone() is None:
        return False
    indexes = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='wb_local_passage_meta'"
        )
    }
    if not _PASSAGE_META_INDEXES.issubset(indexes):
        return False
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_material'"
    ).fetchone() is not None:
        triggers = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='wb_local_material'"
            )
        }
        if not _PASSAGE_META_TRIGGERS.issubset(triggers):
            return False
    if _is_passage_meta_dirty(db):
        return False
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage'"
    ).fetchone() is None:
        return True
    return _passage_meta_stats_match(db)


def _ensure_passage_meta(db):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage'"
    ).fetchone() is None:
        return
    db.execute(_PASSAGE_META_DDL)
    db.execute(_PASSAGE_META_IDX_CHUNK)
    db.execute(_PASSAGE_META_IDX_ORD)
    db.execute(_PASSAGE_META_DIRTY_DDL)
    db.execute("INSERT OR IGNORE INTO wb_local_passage_meta_dirty(id, dirty) VALUES (1, 0)")
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_material'"
    ).fetchone() is not None:
        db.execute(_PASSAGE_META_TRG_DEL)
        db.execute(_PASSAGE_META_TRG_INS)
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_witness'"
    ).fetchone() is not None:
        for ev in ("update", "delete"):
            db.execute(
                f"CREATE TRIGGER IF NOT EXISTS wm_guard_local_passage_meta_{ev} AFTER {ev} ON wb_local_passage_meta"
                " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
            )
    if _is_passage_meta_dirty(db) or not _passage_meta_stats_match(db):
        db.execute("PRAGMA secure_delete=ON")
        db.execute("DELETE FROM wb_local_passage_meta")
        db.execute(
            """INSERT INTO wb_local_passage_meta
               (passage_rowid, meeting_id, doc_id, chunk_id, ordinal, locator_label, text)
               SELECT rowid, meeting_id, doc_id, chunk_id, ordinal, locator_label, text
               FROM wb_local_passage"""
        )
        db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")


def remove_materials(db, mid, doc_id=None):
    # The document ID is the generation fence: reattaching always creates a new one.
    db.execute("PRAGMA secure_delete=ON")
    where, params = "meeting_id=?", (mid,)
    if doc_id is not None:
        where, params = "meeting_id=? AND doc_id=?", (mid, doc_id)
    has_meta = _has_passage_meta_table(db)
    was_clean = has_meta and not _is_passage_meta_dirty(db)
    used_fast_path = False
    if has_meta:
        rowids = [
            r[0]
            for r in db.execute(
                "SELECT passage_rowid FROM wb_local_passage_meta WHERE " + where, params
            )
        ]
        expected = db.execute(
            "SELECT COALESCE(SUM(chunk_count), 0) FROM wb_local_material WHERE " + where, params
        ).fetchone()[0]
        if was_clean and len(rowids) == expected:
            for offset in range(0, len(rowids), 500):
                chunk = rowids[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                db.execute(f"DELETE FROM wb_local_passage WHERE rowid IN ({placeholders})", chunk)
            if rowids:
                db.execute("DELETE FROM wb_local_passage_meta WHERE " + where, params)
            used_fast_path = True
        else:
            db.execute("DELETE FROM wb_local_passage WHERE " + where, params)
            db.execute("DELETE FROM wb_local_passage_meta WHERE " + where, params)
    else:
        db.execute("DELETE FROM wb_local_passage WHERE " + where, params)
    deleted = db.execute("DELETE FROM wb_local_material WHERE " + where, params)
    if deleted.rowcount:
        db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
        if was_clean and used_fast_path:
            db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")
    if doc_id is not None:
        require(deleted.rowcount == 1, "资料已移除或不属于本场会议", 404)


class MeetingReferences:
    def __init__(self, workbench):
        self.wb = workbench
        self.store = workbench.store
        with self.store.read_transaction() as db:
            synced = _passage_meta_synced(db)
        if not synced:
            with self.store.transaction() as db:
                _ensure_passage_meta(db)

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
            if not _has_passage_meta_table(db) or _is_passage_meta_dirty(db):
                _ensure_passage_meta(db)
            was_clean = not _is_passage_meta_dirty(db)
            names = {r[0] for r in db.execute("SELECT file_name FROM wb_local_material WHERE meeting_id=?", (mid,))}
            require(name not in names, "本场已有同名资料，请先移除或改名", 409)
            require(len(names) < MAX_DOCS_PER_MEETING, f"本场最多添加 {MAX_DOCS_PER_MEETING} 份资料", 409)
            db.execute("""INSERT INTO wb_local_material
                       (doc_id,meeting_id,file_name,chunk_count,created_at,extraction_note) VALUES(?,?,?,?,?,?)""",
                       (doc_id, mid, name, len(parsed.chunks), time.time(), parsed.warning))
            base_rowid = max(
                db.execute("SELECT COALESCE(MAX(rowid), 0) FROM wb_local_passage").fetchone()[0],
                db.execute("SELECT COALESCE(MAX(passage_rowid), 0) FROM wb_local_passage_meta").fetchone()[0],
            )
            rows = [
                (base_rowid + idx, mid, doc_id, c.chunk_id, c.chunk_index, c.locator_label, c.text)
                for idx, c in enumerate(parsed.chunks, start=1)
            ]
            db.executemany(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                rows,
            )
            db.executemany(
                "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                rows,
            )
            if was_clean:
                db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")
        return {"doc_id": doc_id, "file_name": name, "chunk_count": len(parsed.chunks),
                "extraction_note": parsed.warning}

    def search(self, principal, mid, query):
        require(isinstance(query, str) and 0 < len(query.strip()) <= 100 and "\x00" not in query,
                "请输入不超过 100 字的关键词", 400)
        query = query.strip()
        # SQLite trigrams index phrases of at least 3 characters. Short CJK words
        # use an indexed per-meeting scan on wb_local_passage_meta and never become
        # web queries or model prompts.
        for attempt in range(2):
            need_resync = False
            with self.store.read_transaction() as db:
                self._owner(db, principal, mid)
                if len(query) < 3 and attempt == 0 and _is_passage_meta_dirty(db):
                    need_resync = True
                else:
                    searched = {row[0] for row in db.execute(
                        "SELECT doc_id FROM wb_local_material WHERE meeting_id=?", (mid,))}
                    if len(query) >= 3:
                        term = '"' + query.replace('"', '""') + '"'
                        hits = [dict(r) for r in db.execute("""
                            SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                            FROM wb_local_passage p JOIN wb_local_material d
                              ON p.doc_id=d.doc_id AND p.meeting_id=d.meeting_id
                            WHERE p.meeting_id=? AND p.text MATCH ?
                            ORDER BY d.created_at, p.ordinal LIMIT 31""", (mid, term))]
                    else:
                        hits = [dict(r) for r in db.execute("""
                            SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                            FROM wb_local_material d JOIN wb_local_passage_meta p
                              ON p.meeting_id=d.meeting_id AND p.doc_id=d.doc_id
                            WHERE d.meeting_id=? AND instr(lower(p.text),lower(?))>0
                            ORDER BY d.created_at, p.ordinal LIMIT 31""", (mid, query))]
            if need_resync:
                with self.store.transaction() as db:
                    _ensure_passage_meta(db)
                continue
            break
        # Filtering after LIMIT can discard every hit while another document
        # still matches. Reject the entire stale snapshot, including its count.
        current = self.list_for_meeting(principal, mid)
        require(searched == {d["doc_id"] for d in current}, "资料范围已变，请刷新后重新查找", 409)
        return {"hits": hits[:30], "more": len(hits) > 30, "references": current}

    def locate(self, principal, mid, doc_id, chunk_id):
        for attempt in range(2):
            need_resync = False
            with self.store.read_transaction() as db:
                self._owner(db, principal, mid)
                if attempt == 0 and _is_passage_meta_dirty(db):
                    need_resync = True
                else:
                    row = db.execute("""SELECT ordinal FROM wb_local_passage_meta
                        WHERE meeting_id=? AND doc_id=? AND chunk_id=?""", (mid, doc_id, chunk_id)).fetchone()
                    require(row is not None, "资料已移除或片段不存在", 404)
                    chunks = [dict(r) for r in db.execute("""SELECT chunk_id, locator_label, text
                        FROM wb_local_passage_meta WHERE meeting_id=? AND doc_id=? AND ordinal BETWEEN ? AND ?
                        ORDER BY ordinal""", (mid, doc_id, row[0] - 1, row[0] + 1))]
            if need_resync:
                with self.store.transaction() as db:
                    _ensure_passage_meta(db)
                continue
            break
        require(any(d["doc_id"] == doc_id for d in self.list_for_meeting(principal, mid)), "资料已移除", 404)
        return {"chunks": chunks}

    def delete(self, principal, mid, doc_id):
        with self.store.transaction() as db:
            self._owner(db, principal, mid)
            remove_materials(db, mid, doc_id)
        # Logical removal is immediate; derived-index maintenance is separate.
        return {"deleted": True, "attachment_index_maintenance_pending": True}
