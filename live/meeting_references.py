"""Owner-only local passages. No raw copies, archive files, model hooks or background jobs."""
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from itertools import groupby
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
_LOCAL_SEARCH_META_CHUNK_LIMIT = 2000
_LOCAL_SEARCH_DF_THRESHOLD = 250


def _has_non_ascii_cased(text):
    return any(ord(c) > 127 and (c.lower() != c.upper() or c.casefold() != c) for c in text)


def _has_passage_meta_table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage_meta'"
    ).fetchone() is not None


def _has_fts_docsize_table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage_docsize'"
    ).fetchone() is not None


def _fts_max_rowid(db):
    if _has_fts_docsize_table(db):
        return db.execute("SELECT COALESCE(MAX(id), 0) FROM wb_local_passage_docsize").fetchone()[0]
    return db.execute("SELECT COALESCE(MAX(rowid), 0) FROM wb_local_passage").fetchone()[0]


def _is_passage_meta_dirty(db):
    try:
        row = db.execute("SELECT dirty FROM wb_local_passage_meta_dirty WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return True
    return row is None or row[0] != 0


def _standard_passage_content(db):
    return [r[1] for r in db.execute("PRAGMA table_info(wb_local_passage_content)")] == [
        "id", "c0", "c1", "c2", "c3", "c4", "c5"
    ]


_PASSAGE_CHECK_TRIGGERS = {
    f"check_{table}_{op}": (table, op)
    for table in ("wb_local_passage_content", "wb_local_passage_meta")
    for op in ("insert", "delete", "update")
}


def _passage_schema_cookie(db):
    # Column replacement via DDL does not fire row triggers. Ignore only creation
    # of SQLite's own planner statistics tables by the first ANALYZE.
    schema = db.execute("PRAGMA main.schema_version").fetchone()[0]
    stats = db.execute(
        "SELECT COUNT(*) FROM main.sqlite_master WHERE type='table' AND name GLOB 'sqlite_stat[1-4]'"
    ).fetchone()[0]
    return schema - stats


def _remember_passage_check(db):
    # Keep the proof in the verifying writer's TEMP database. Its changes roll
    # back with savepoints and never add triggers to an older client's schema.
    if not hasattr(db, "idle_writer_confirms") or not db.in_transaction or not _standard_passage_content(db):
        return
    if not db.execute("SELECT 1 FROM wb_local_passage_meta LIMIT 1").fetchone():
        return
    try:
        db.execute("CREATE TEMP TABLE IF NOT EXISTS wb_passage_check(version INTEGER, temp_cookie INTEGER, main_cookie INTEGER)")
        db.execute("DELETE FROM temp.wb_passage_check")
        for name, (table, op) in _PASSAGE_CHECK_TRIGGERS.items():
            db.execute(f"DROP TRIGGER IF EXISTS temp.{name}")
            db.execute(f"""CREATE TEMP TRIGGER {name} AFTER {op} ON main.{table}
                           BEGIN DELETE FROM wb_passage_check; END""")
        db.execute("INSERT INTO temp.wb_passage_check VALUES (?,?,?)", (
            db.execute("PRAGMA main.data_version").fetchone()[0],
            db.execute("PRAGMA temp.schema_version").fetchone()[0],
            _passage_schema_cookie(db),
        ))
    except sqlite3.OperationalError:
        # Defensive SQLite forbids even temporary triggers on FTS shadow tables.
        # No receipt means the ordinary exact check remains in effect.
        return


def _writer_passages_unchanged(writer):
    row = writer.execute("SELECT version, temp_cookie, main_cookie FROM temp.wb_passage_check").fetchone()
    return (row is not None and row[0] == writer.execute("PRAGMA main.data_version").fetchone()[0]
            and row[1] == writer.execute("PRAGMA temp.schema_version").fetchone()[0]
            and row[2] == _passage_schema_cookie(writer))


def _writer_passages_unchanged_safe(writer):
    try:
        return _writer_passages_unchanged(writer)
    except sqlite3.OperationalError:
        return False


def _passage_meta_stats_match(db, meeting_id=None):
    # Compare identities as well as counts: row IDs can be reused or swapped.
    # The standard content-backed FTS5 layout allows one ordered B-tree walk
    # without a virtual-table round trip per row. Fall back on other layouts.
    if _standard_passage_content(db):
        passages = """(SELECT id AS rowid,c0 AS meeting_id,c1 AS doc_id,c2 AS chunk_id,
                       c3 AS ordinal,c4 AS locator_label,c5 AS text FROM wb_local_passage_content)"""
    else:
        passages = "wb_local_passage"
    mismatch = """m.meeting_id IS NOT p.meeting_id OR m.doc_id IS NOT p.doc_id
                  OR m.chunk_id IS NOT p.chunk_id OR m.ordinal IS NOT p.ordinal
                  OR m.locator_label IS NOT p.locator_label OR m.text IS NOT p.text"""
    if meeting_id is not None:
        # A single meeting's materials panel must not walk the entire library.
        return db.execute(f"""
            SELECT 1 FROM wb_local_material d WHERE d.meeting_id=? AND
                (d.chunk_count IS NOT (SELECT COUNT(*) FROM wb_local_passage_meta m
                  WHERE m.meeting_id=d.meeting_id AND m.doc_id=d.doc_id)
                 OR EXISTS (SELECT 1 FROM wb_local_passage_meta m
                   LEFT JOIN {passages} p ON p.rowid=m.passage_rowid
                   WHERE m.meeting_id=d.meeting_id AND m.doc_id=d.doc_id
                     AND (p.rowid IS NULL OR {mismatch}))) LIMIT 1""", (meeting_id,)).fetchone() is None
    return db.execute(f"""
        SELECT COUNT(*) = (SELECT COUNT(*) FROM wb_local_passage_meta)
          AND COUNT(CASE WHEN m.passage_rowid IS NULL OR {mismatch} THEN 1 END) = 0
        FROM {passages} p
        LEFT JOIN wb_local_passage_meta m ON m.passage_rowid=p.rowid""").fetchone()[0] == 1


def _passage_meta_schema_ready(db):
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
    return not _is_passage_meta_dirty(db)


def _passage_meta_synced(db, *, meeting_id=None):
    if not _passage_meta_schema_ready(db):
        return False
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage'"
    ).fetchone() is None:
        return True
    if hasattr(db, "idle_writer_confirms") and db.idle_writer_confirms(_writer_passages_unchanged):
        return True
    return _passage_meta_stats_match(db, meeting_id)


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
        if not _passage_meta_stats_match(db):
            return
    _remember_passage_check(db)


def remove_materials(db, mid, doc_id=None):
    # The document ID is the generation fence: reattaching always creates a new one.
    db.execute("PRAGMA secure_delete=ON")
    where, params = "meeting_id=?", (mid,)
    if doc_id is not None:
        where, params = "meeting_id=? AND doc_id=?", (mid, doc_id)
    has_meta = _has_passage_meta_table(db)
    was_clean = has_meta and not _is_passage_meta_dirty(db)
    previously_verified = was_clean and _writer_passages_unchanged_safe(db)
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
            removed = 0
            for offset in range(0, len(rowids), 500):
                chunk = rowids[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                removed += db.execute(
                    f"DELETE FROM wb_local_passage WHERE rowid IN ({placeholders}) AND " + where,
                    (*chunk, *params),
                ).rowcount
            used_fast_path = removed == expected
        if not used_fast_path:
            db.execute("DELETE FROM wb_local_passage WHERE " + where, params)
        db.execute("DELETE FROM wb_local_passage_meta WHERE " + where, params)
    else:
        db.execute("DELETE FROM wb_local_passage WHERE " + where, params)
    deleted = db.execute("DELETE FROM wb_local_material WHERE " + where, params)
    if deleted.rowcount:
        db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
        if was_clean and used_fast_path:
            db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")
            if previously_verified:
                _remember_passage_check(db)
    if doc_id is not None:
        require(deleted.rowcount == 1, "资料已移除或不属于本场会议", 404)


class MeetingReferences:
    def __init__(self, workbench):
        self.wb = workbench
        self.store = workbench.store
        with self.store.read_transaction(fenced=True) as db:
            has_witness = (
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_witness'").fetchone()
                is not None
            )
            has_passages = (
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage'").fetchone()
                is not None
            )
            schema_ready = _passage_meta_schema_ready(db)
            already_confirmed = (
                schema_ready
                and has_passages
                and hasattr(db, "idle_writer_confirms")
                and db.idle_writer_confirms(_writer_passages_unchanged)
            )
            has_meta_rows = (
                schema_ready
                and has_passages
                and not already_confirmed
                and db.execute("SELECT 1 FROM wb_local_passage_meta LIMIT 1").fetchone() is not None
            )
            if already_confirmed or (schema_ready and not has_passages):
                synced = True
            elif not schema_ready:
                synced = False
            elif has_meta_rows:
                # Verify once on the writer so we can seed temp.wb_passage_check
                # without scanning wb_local_passage_content twice.
                synced = None
            else:
                synced = _passage_meta_stats_match(db)
            # The host installs the minutes fence after creating the workbench.
            # Rebuilding protected rows earlier would invalidate a healthy library.
            self._pending_repair = (
                synced is False
                and not getattr(self.store, "_minutes_restore_fence", None)
                and has_witness
            )
        if synced is None:
            with self.store.transaction() as db:
                synced = _passage_meta_synced(db)
                if synced:
                    _remember_passage_check(db)
                else:
                    self._pending_repair = (
                        not getattr(self.store, "_minutes_restore_fence", None) and has_witness
                    )
                    if not self._pending_repair:
                        _ensure_passage_meta(db)
        elif not synced and not self._pending_repair:
            with self.store.transaction() as db:
                _ensure_passage_meta(db)

    def finish_startup(self):
        if not self._pending_repair:
            return
        from live.minutes_restore import check_current

        with self.store.transaction() as db:
            check_current(self.store, db)
            _ensure_passage_meta(db)
        self._pending_repair = False

    def _owner(self, db, principal, mid):
        if getattr(self.store, "_minutes_restore_fence", None) is not None:
            from live.minutes_restore import check_current

            check_current(self.store, db)
        meeting = self.wb._meeting(db, principal, mid)
        self.store._acl(db, principal, meeting["project_id"], {"owner"})
        require(meeting["state"] in {"active", "ended"}, "本场会议暂不可用", 409)

    def list_for_meeting(self, principal, mid):
        with self.store.read_transaction(fenced=True) as db:
            self._owner(db, principal, mid)
            return [dict(row) for row in db.execute(
                "SELECT doc_id,file_name,chunk_count,extraction_note FROM wb_local_material WHERE meeting_id=? ORDER BY created_at",
                (mid,))]

    def attach(self, principal, mid, filename, raw):
        name = unicodedata.normalize("NFC", Path(filename or "").name.strip())
        require(0 < len(name) <= 180 and not any(ord(c) < 32 or c == "\\" for c in name),
                "请使用有效文件名", 400)
        with self.store.read_transaction(fenced=True) as db:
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
            previously_verified = was_clean and (
                _writer_passages_unchanged_safe(db)
                or (
                    db.execute("SELECT 1 FROM wb_local_passage_meta LIMIT 1").fetchone() is None
                    and db.execute("SELECT 1 FROM wb_local_passage LIMIT 1").fetchone() is None
                )
            )
            names = {r[0] for r in db.execute("SELECT file_name FROM wb_local_material WHERE meeting_id=?", (mid,))}
            require(name not in names, "本场已有同名资料，请先移除或改名", 409)
            require(len(names) < MAX_DOCS_PER_MEETING, f"本场最多添加 {MAX_DOCS_PER_MEETING} 份资料", 409)
            db.execute("""INSERT INTO wb_local_material
                       (doc_id,meeting_id,file_name,chunk_count,created_at,extraction_note) VALUES(?,?,?,?,?,?)""",
                       (doc_id, mid, name, len(parsed.chunks), time.time(), parsed.warning))
            base_rowid = max(
                _fts_max_rowid(db),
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
                if previously_verified:
                    _remember_passage_check(db)
        return {"doc_id": doc_id, "file_name": name, "chunk_count": len(parsed.chunks),
                "extraction_note": parsed.warning}

    @staticmethod
    def _search_passage_meta(db, mid, mat_rows, query):
        # Equal creation times share one ordering by ordinal. Rowid breaks ties
        # in the same order as the original FTS scan, even for older imports.
        hits = []
        term = '"' + query.replace('"', '""') + '"' if len(query) >= 3 else None
        short_lower = query.lower() if term is None and _has_non_ascii_cased(query) else None
        for _, documents in groupby(mat_rows, key=lambda row: row["created_at"]):
            names = {row["doc_id"]: row["file_name"] for row in documents}
            placeholders = ",".join("?" for _ in names)
            scope = f"meeting_id=? AND doc_id IN ({placeholders})"
            params = (mid, *names)
            if term is not None:
                # Python and SQLite lower() both differ from the FTS5 tokenizer
                # (e.g. µ vs μ). Probe just this group's rowid range. Imported
                # rowids need not be contiguous, so retain the outer scope.
                lo, hi = db.execute(
                    f"SELECT MIN(passage_rowid), MAX(passage_rowid) FROM wb_local_passage_meta WHERE {scope}",
                    params,
                ).fetchone()
                if lo is None:
                    continue
                condition = """AND passage_rowid IN (
                    SELECT rowid FROM wb_local_passage WHERE rowid BETWEEN ? AND ? AND text MATCH ?
                )"""
                params += (lo, hi, term)
            elif short_lower is not None:
                condition = ""
            else:
                condition = "AND instr(lower(text), lower(?)) > 0"
                params += (query,)
            limit = -1 if short_lower is not None else 31 - len(hits)
            rows = db.execute(
                f"""SELECT doc_id, chunk_id, locator_label, text
                    FROM wb_local_passage_meta WHERE {scope} {condition}
                    ORDER BY ordinal, passage_rowid LIMIT ?""",
                (*params, limit),
            )
            for row in rows:
                if short_lower is not None and short_lower not in row["text"].lower():
                    continue
                hits.append({**dict(row), "file_name": names[row["doc_id"]]})
                if len(hits) == 31:
                    return hits
        return hits

    def search(self, principal, mid, query):
        require(isinstance(query, str) and 0 < len(query.strip()) <= 100 and "\x00" not in query,
                "请输入不超过 100 字的关键词", 400)
        query = query.strip()
        # SQLite trigrams index phrases of at least 3 characters. Short CJK words
        # use an indexed per-meeting scan on wb_local_passage_meta and never become
        # web queries or model prompts.
        with self._passage_reader(principal, mid) as db:
            mat_rows = db.execute(
                """SELECT doc_id, file_name, chunk_count, created_at
                   FROM wb_local_material
                   WHERE meeting_id=?
                   ORDER BY created_at, doc_id""",
                (mid,),
            ).fetchall()
            searched = {row[0] for row in mat_rows}
            total_chunks = sum(int(row[2] or 0) for row in mat_rows)
            if not searched:
                hits = []
            elif len(query) < 3:
                hits = self._search_passage_meta(db, mid, mat_rows, query)
            elif total_chunks <= _LOCAL_SEARCH_META_CHUNK_LIMIT and _has_passage_meta_table(db):
                hits = self._search_passage_meta(db, mid, mat_rows, query)
            else:
                term = '"' + query.replace('"', '""') + '"'
                has_meta = _has_passage_meta_table(db)
                df = (
                    db.execute(
                        "SELECT COUNT(*) FROM (SELECT rowid FROM wb_local_passage WHERE text MATCH ? LIMIT 251)",
                        (term,),
                    ).fetchone()[0]
                    if has_meta
                    else None
                )
                if df == 0:
                    hits = []
                elif df is not None and df > _LOCAL_SEARCH_DF_THRESHOLD:
                    hits = self._search_passage_meta(db, mid, mat_rows, query)
                else:
                    hits = [dict(r) for r in db.execute("""
                        SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                        FROM wb_local_passage p JOIN wb_local_material d
                          ON p.doc_id=d.doc_id AND p.meeting_id=d.meeting_id
                        WHERE p.meeting_id=? AND p.text MATCH ?
                        ORDER BY d.created_at, p.ordinal, p.rowid LIMIT 31""", (mid, term))]
        # Filtering after LIMIT can discard every hit while another document
        # still matches. Reject the entire stale snapshot, including its count.
        current = self.list_for_meeting(principal, mid)
        require(searched == {d["doc_id"] for d in current}, "资料范围已变，请刷新后重新查找", 409)
        return {"hits": hits[:30], "more": len(hits) > 30, "references": current}

    @contextmanager
    def _passage_reader(self, principal, mid):
        # The old writer can insert or remove a document between indexed reads.
        # Recheck access and cleanliness in the same snapshot used for the lookup.
        for attempt in range(2):
            with self.store.read_transaction(fenced=True) as db:
                self._owner(db, principal, mid)
                if not self._pending_repair and not _is_passage_meta_dirty(db):
                    yield db
                    return
            require(attempt == 0, "资料范围已变，请刷新后重新查找", 409)
            with self.store.transaction() as db:
                self._owner(db, principal, mid)
                _ensure_passage_meta(db)
            self._pending_repair = False

    def locate(self, principal, mid, doc_id, chunk_id):
        with self._passage_reader(principal, mid) as db:
            row = db.execute("""SELECT ordinal FROM wb_local_passage_meta
                WHERE meeting_id=? AND doc_id=? AND chunk_id=?""", (mid, doc_id, chunk_id)).fetchone()
            require(row is not None, "资料已移除或片段不存在", 404)
            chunks = [dict(r) for r in db.execute("""SELECT chunk_id, locator_label, text
                FROM wb_local_passage_meta WHERE meeting_id=? AND doc_id=? AND ordinal BETWEEN ? AND ?
                ORDER BY ordinal""", (mid, doc_id, row[0] - 1, row[0] + 1))]
        require(any(d["doc_id"] == doc_id for d in self.list_for_meeting(principal, mid)), "资料已移除", 404)
        return {"chunks": chunks}

    def delete(self, principal, mid, doc_id):
        with self.store.transaction() as db:
            self._owner(db, principal, mid)
            remove_materials(db, mid, doc_id)
        # Logical removal is immediate; derived-index maintenance is separate.
        return {"deleted": True, "attachment_index_maintenance_pending": True}
