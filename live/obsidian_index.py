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

from live.obsidian_files import fingerprint, is_vera_generated_header
from live.store import LiveError, require


def normalized(s):
    return unicodedata.normalize("NFKC", s).casefold().strip()


def token_list(s):
    """FTS tokens for contiguous CJK words and Latin words (no generative expansion)."""
    tokens = []
    for run in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", normalized(s)):
        if "\u3400" <= run[0] <= "\u9fff":
            tokens += ["u" + format(ord(c), "x") for c in run]
            tokens += [
                "b" + format(ord(a), "x") + format(ord(b), "x")
                for a, b in zip(run, run[1:])
            ]
        else:
            tokens.append("w" + run)
    return list(dict.fromkeys(tokens))


class LocalIndex:
    def __init__(self):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.stamps = {}
        self.next_refresh = 0.0
        try:
            self.conn.execute(
                "CREATE VIRTUAL TABLE snippets USING fts5(tokens, path UNINDEXED, line UNINDEXED, raw UNINDEXED, mark UNINDEXED)"
            )
        except BaseException:
            self.conn.close()
            raise

    def close(self):
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None

    def refresh(self, fs, folders, knownpaths, fingerprints, authorize, denied=None):
        from live.obsidian_query import body_lines

        require(self.conn is not None, "索引已撤销", 403)
        if time.monotonic() < self.next_refresh:
            return
        prev_stamps = dict(self.stamps)
        seen = set()
        total = 0
        try:
            for path in fs.walk_md(folders, authorize=authorize):
                # No read outside the declared scope. Recheck before each new file, not only when returning results.
                authorize()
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
                    self.conn.execute("DELETE FROM snippets WHERE path=?", (path,))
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

                def rows():
                    # A pasted boilerplate repeated 200 times on one page should not build 200 index rows.
                    indexed = set()
                    for ix, raw in body_lines(payload):
                        if denied and denied.line(raw):
                            continue
                        h = fingerprint(normalized(raw).encode())
                        if h in indexed:
                            continue
                        indexed.add(h)
                        lineage = 2 if h in fingerprints else int(auto)
                        yield (
                            " ".join(token_list(raw + " " + PurePosixPath(path).stem)),
                            path,
                            ix,
                            raw,
                            lineage,
                        )

                self.conn.executemany("INSERT INTO snippets VALUES(?,?,?,?,?)", rows())
                self.stamps[path] = stamp
            gone = self.stamps.keys() - seen
            for path in gone:
                self.conn.execute("DELETE FROM snippets WHERE path=?", (path,))
                self.stamps.pop(path, None)
            self.conn.commit()
            self.next_refresh = time.monotonic() + 5.0
        except BaseException:
            if self.conn is not None:
                self.conn.rollback()
            self.stamps = prev_stamps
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
                    "SELECT path,line,raw,mark FROM snippets WHERE snippets MATCH ? ORDER BY rank,rowid LIMIT ? OFFSET ?",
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
            authorize()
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

    def get(self, vid, epoch):
        with self.lock:
            require(not self.closed, "本机索引已关闭", 409)
            idx = self.items.get((vid, epoch))
            if idx is None:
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
