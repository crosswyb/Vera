"""A rebuildable, in-memory FTS cache scoped to one owner, grant epoch and read scope.

No cloud path or persistence. Missing SQLite FTS uses the caller's explicit local fallback.
"""

import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import PurePosixPath
from live.obsidian_relevance import features, score

from live.obsidian_files import VaultFS, fingerprint, is_vera_generated_header
from live.store import LiveError, require

_TOKEN_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+")
_EMPTY_SHA256 = fingerprint(b"")


def normalized(s):
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    return s.casefold().strip()


def _tokens_from_normalized(norm_s):
    tokens = []
    extend = tokens.extend
    append = tokens.append
    for run in _TOKEN_RE.findall(norm_s):
        if "\u3400" <= run[0] <= "\u9fff":
            hx = [f"{ord(c):x}" for c in run]
            extend(["u" + h for h in hx])
            if len(hx) > 1:
                extend(["b" + a + b for a, b in zip(hx, hx[1:])])
        else:
            append("w" + run)
    return list(dict.fromkeys(tokens))


def token_list(s):
    """FTS tokens for contiguous CJK words and Latin words (no generative expansion)."""
    return _tokens_from_normalized(normalized(s))


def _stem_tokens(path):
    return tuple(_tokens_from_normalized(normalized(PurePosixPath(path).stem)))


def _merge_tokens(raw_tokens, stem_tokens):
    if not stem_tokens:
        return " ".join(raw_tokens)
    if not raw_tokens:
        return " ".join(stem_tokens)
    seen = set(raw_tokens)
    extra = [t for t in stem_tokens if t not in seen]
    if not extra:
        return " ".join(raw_tokens)
    return " ".join((*raw_tokens, *extra))


def _authorize_strict(authorize):
    strict = getattr(authorize, "strict", None)
    if strict is not None:
        strict()
    else:
        authorize()


class LocalIndex:
    def __init__(self):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.stamps = {}
        self.next_refresh = 0.0
        self._next_rowid = 1
        try:
            self.conn.execute(
                "CREATE TABLE snippet_files("
                "id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL UNIQUE, "
                "start_rowid INTEGER NOT NULL, "
                "end_rowid INTEGER NOT NULL)"
            )
            self.conn.execute(
                "CREATE TABLE snippet_rows("
                "rowid INTEGER PRIMARY KEY, "
                "file_id INTEGER NOT NULL, "
                "line INTEGER NOT NULL, "
                "raw TEXT NOT NULL, "
                "mark INTEGER NOT NULL)"
            )
            self.conn.execute(
                "CREATE VIEW snippets AS "
                "SELECT r.rowid AS rowid, f.path AS path, r.line AS line, r.raw AS raw, r.mark AS mark "
                "FROM snippet_rows r JOIN snippet_files f ON f.id = r.file_id"
            )
            self.conn.execute(
                "CREATE VIEW snippet_fts_stub AS SELECT rowid, '' AS tokens FROM snippet_rows"
            )
            self.conn.execute(
                "CREATE VIRTUAL TABLE snippets_fts USING fts5("
                "tokens, content='snippet_fts_stub', content_rowid='rowid')"
            )
        except BaseException:
            self.conn.close()
            raise

    def close(self):
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None

    def _delete_path(self, path):
        row = self.conn.execute(
            "SELECT id, start_rowid, end_rowid FROM snippet_files WHERE path=?",
            (path,),
        ).fetchone()
        if row is None:
            return
        file_id, start_rid, end_rid = row
        old_rows = self.conn.execute(
            "SELECT rowid, raw FROM snippet_rows WHERE rowid >= ? AND rowid < ?",
            (start_rid, end_rid),
        ).fetchall()
        if old_rows:
            stem_toks = _stem_tokens(path)
            self.conn.executemany(
                "INSERT INTO snippets_fts(snippets_fts, rowid, tokens) VALUES('delete',?,?)",
                (
                    (rid, _merge_tokens(_tokens_from_normalized(normalized(raw)), stem_toks))
                    for rid, raw in old_rows
                ),
            )
            self.conn.execute(
                "DELETE FROM snippet_rows WHERE rowid >= ? AND rowid < ?",
                (start_rid, end_rid),
            )
        self.conn.execute("DELETE FROM snippet_files WHERE id=?", (file_id,))

    def refresh(self, fs, folders, knownpaths, fingerprints, authorize, denied=None):
        from live.obsidian_query import body_lines
        from live.obsidian_suppression import Denials

        require(self.conn is not None, "索引已撤销", 403)
        if time.monotonic() < self.next_refresh:
            return
        _authorize_strict(authorize)
        prev_stamps = dict(self.stamps)
        prev_next_rowid = self._next_rowid
        seen = set()
        total = 0
        # Custom policies can reject a line without any persisted tokens.
        fast_denials = type(denied) is Denials
        has_denials = bool(denied and (not fast_denials or denied.tokens or denied.curr))
        use_fast_walk = (
            isinstance(fs, VaultFS)
            and type(fs).file_stamp is VaultFS.file_stamp
            and "file_stamp" not in fs.__dict__
            and type(fs).walk_md is VaultFS.walk_md
            and "walk_md" not in fs.__dict__
        )
        try:
            if use_fast_walk:
                entries = fs.walk_md_stamps(folders, authorize=authorize)
            else:
                entries = ((path, None) for path in fs.walk_md(folders, authorize=authorize))
            for path, stamp in entries:
                # No read outside the declared scope. Recheck before each new file, not only when returning results.
                authorize()
                if stamp is None:
                    try:
                        stamp = fs.file_stamp(path)
                    except (OSError, LiveError):
                        continue
                total += stamp[2]
                require(
                    total <= 256 * 1024 * 1024,
                    "授权索引超过本机容量预算；请选择较小的目录",
                    409,
                )
                seen.add(path)
                if self.stamps.get(path) == stamp:
                    continue
                if path in self.stamps:
                    self._delete_path(path)
                try:
                    payload, _ = fs.read(path)
                except (OSError, LiveError):
                    self.stamps.pop(path, None)
                    continue
                authorize()
                if denied and denied.page(payload):
                    self.stamps[path] = stamp
                    continue
                auto = path in knownpaths or is_vera_generated_header(payload)
                stem_toks = _stem_tokens(path)

                # A pasted boilerplate repeated 200 times on one page should not build 200 index rows.
                indexed = set()
                fts_rows = []
                meta_rows = []
                start_rid = self._next_rowid
                rid = start_rid
                for ix, raw in body_lines(payload):
                    norm_raw = normalized(raw)
                    h = fingerprint(norm_raw.encode()) if norm_raw else _EMPTY_SHA256
                    if has_denials:
                        if fast_denials:
                            if denied.line(raw, norm=norm_raw, raw_hash=h):
                                continue
                        elif denied.line(raw):
                            continue
                    if h in indexed:
                        continue
                    indexed.add(h)
                    lineage = 2 if h in fingerprints else int(auto)
                    toks = _merge_tokens(_tokens_from_normalized(norm_raw), stem_toks)
                    fts_rows.append((rid, toks))
                    meta_rows.append((rid, ix, raw, lineage))
                    rid += 1

                if fts_rows:
                    self._next_rowid = rid
                    file_id = self.conn.execute(
                        "INSERT INTO snippet_files(path, start_rowid, end_rowid) VALUES(?,?,?)",
                        (path, start_rid, rid),
                    ).lastrowid
                    self.conn.executemany(
                        "INSERT INTO snippet_rows(rowid, file_id, line, raw, mark) VALUES(?,?,?,?,?)",
                        ((r_id, file_id, ix, raw, lineage) for r_id, ix, raw, lineage in meta_rows),
                    )
                    self.conn.executemany(
                        "INSERT INTO snippets_fts(rowid, tokens) VALUES(?,?)",
                        fts_rows,
                    )
                self.stamps[path] = stamp
            gone = self.stamps.keys() - seen
            for path in gone:
                self._delete_path(path)
                self.stamps.pop(path, None)
            _authorize_strict(authorize)
            self.conn.commit()
            self.next_refresh = time.monotonic() + 5.0
        except BaseException:
            if self.conn is not None:
                self.conn.rollback()
            self.stamps = prev_stamps
            self._next_rowid = prev_next_rowid
            raise

    def page(
        self,
        fs,
        folders,
        knownpaths,
        fingerprints,
        authorize,
        query,
        *,
        limit=25,
        cursor=0,
        denied=None,
    ):
        from live.obsidian_query import body_lines

        with self.lock:
            self.refresh(fs, folders, knownpaths, fingerprints, authorize, denied)
            keys = features(query)
            words = list(
                dict.fromkeys(
                    t
                    for w in (*keys[0], *keys[1])
                    for t in token_list(w)
                    if len(w) == 1 or t.startswith(("b", "w"))
                )
            )
            if not words:
                return {
                    "results": [],
                    "next_cursor": None,
                    "complete": True,
                    "source": "本机全文索引",
                    "cloud_used": False,
                    "indexed_files": len(self.stamps),
                }
            # OR retrieves partial lexical overlap; the scorer combines substantive matches, title and conservative alternatives.
            expr = " OR ".join('"' + word + '"' for word in words[:180])
            hits = []
            pos = cursor
            read = {}
            complete = False
            # Rank in stable bounded windows; cursor can advance through *all* matches, not just a cutoff.
            # Same normalized question, unchanged local files and grant yield the same page boundaries.
            window = 192
            for ignored in range(8):
                base = pos // window * window
                fetched = self.conn.execute(
                    "SELECT sf.path, r.line, r.raw, r.mark "
                    "FROM snippets_fts f "
                    "JOIN snippet_rows r ON r.rowid = f.rowid "
                    "JOIN snippet_files sf ON sf.id = r.file_id "
                    "WHERE snippets_fts MATCH ? "
                    "ORDER BY f.rank, f.rowid LIMIT ? OFFSET ?",
                    (expr, window + 1, base),
                ).fetchall()
                block = fetched[:window]
                scored = [
                    (score(query, keys, row[0], row[2]), i, row)
                    for i, row in enumerate(block)
                ]
                ranked = sorted(scored, key=lambda a: (-a[0], a[1]))
                for sc, _, (path, ix, stored, mark) in ranked[pos - base :]:
                    pos += 1
                    if sc <= 0:
                        continue
                    if path not in read:
                        authorize()
                        try:
                            latest = fs.read(path)[0]
                            read[path] = (
                                {}
                                if denied and denied.page(latest)
                                else dict(body_lines(latest))
                            )
                        except (OSError, LiveError):
                            read[path] = {}
                    if (denied and denied.line(stored)) or read[path].get(ix) != stored:
                        self.next_refresh = 0
                        continue
                    source = (
                        "Vera 生成内容（非独立证据）"
                        if mark == 2
                        else "笔记记录（来源待核）"
                        if mark == 1
                        else "笔记记录"
                    )
                    if any(x["text"] == stored[:1600] for x in hits):
                        continue
                    hits.append(
                        {
                            "path": path,
                            "line": ix,
                            "text": stored[:1600],
                            "source": source,
                            "independent_evidence": False,
                        }
                    )
                    if len(hits) >= limit:
                        break
                complete = pos - base >= len(block) and len(fetched) <= window
                if len(hits) >= limit or complete:
                    break
            _authorize_strict(authorize)
            return {
                "results": hits,
                "next_cursor": None if complete else pos,
                "complete": complete,
                "source": "本机全文索引",
                "cloud_used": False,
                "indexed_files": len(self.stamps),
            }


class IndexPool:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}
        self.closed = False

    def get(self, vid, epoch, *, authorize=None):
        with self.lock:
            require(not self.closed, "本机索引已关闭", 409)
            idx = self.items.get((vid, epoch))
            if idx is None:
                # Serialize the last grant check and insertion with drop(). A
                # reader delayed before get() must not revive a retired epoch.
                if authorize is not None:
                    authorize()
                idx = self.items[(vid, epoch)] = LocalIndex()
            return idx

    def drop(self, vid):
        with self.lock:
            obsolete = [self.items.pop(k) for k in tuple(self.items) if k[0] == vid]
        for item in obsolete:
            item.close()

    def discard(self, vid, epoch):
        with self.lock:
            item = self.items.pop((vid, epoch), None)
        if item:
            item.close()

    def close(self):
        with self.lock:
            self.closed = True
            obsolete = list(self.items.values())
            self.items.clear()
        for item in obsolete:
            item.close()
