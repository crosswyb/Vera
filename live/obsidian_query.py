"""Local-only explicit lookup. No network, model tools, attachment fetch or note execution."""

import collections
import json
import os
import select
import sqlite3
import stat
import threading
import time
import unicodedata
from live.obsidian_relevance import features, score
from pathlib import PurePosixPath

from live.obsidian_files import (
    FILE_FLAGS,
    VaultFS,
    components,
    fingerprint,
    frontmatter_all_vera_ids,
    is_vera_generated_header,
    parse_yaml_scalar,
    split_frontmatter,
)
from live.obsidian_render import opaque
from live.obsidian_vault import ART, REL, USE, scoped, tags
from live.store import LiveError, require

_ENTITY_KQ_MAX_FDS = 48
_ENTITY_KQ_FLAGS = (
    (
        getattr(select, "KQ_NOTE_WRITE", 0)
        | getattr(select, "KQ_NOTE_EXTEND", 0)
        | getattr(select, "KQ_NOTE_ATTRIB", 0)
        | getattr(select, "KQ_NOTE_LINK", 0)
        | getattr(select, "KQ_NOTE_RENAME", 0)
        | getattr(select, "KQ_NOTE_DELETE", 0)
        | getattr(select, "KQ_NOTE_REVOKE", 0)
    )
    if hasattr(select, "kqueue")
    else 0
)


def normalize(s):
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    return s.casefold().strip()


_MD_EXTS = (".md", ".MD", ".Md", ".mD")


def markdown_metadata(name, data):
    # Only bounded header metadata. Do not expose Markdown body as aliases or properties.
    base = name.rsplit("/", 1)[-1]
    stem = base[:-3] if base.endswith(_MD_EXTS) else PurePosixPath(base).stem
    result = {
        "name": stem,
        "aliases": [],
        "organization": "",
        "type": "",
    }
    header_lines, _ = split_frontmatter(data, max_bytes=8192, max_lines=160, allow_unclosed=False)
    if header_lines is None:
        return result
    alias_list = False
    for line in header_lines:
        stripped = line.strip()
        if alias_list:
            if not stripped or stripped.startswith("#"):
                continue
            if line.lstrip().startswith("- "):
                entry = parse_yaml_scalar(line.lstrip().removeprefix("- "))
                if entry and len(entry) <= 160 and len(result["aliases"]) < 32:
                    result["aliases"].append(entry)
                continue
            alias_list = False
        if not line or line[0].isspace() or stripped.startswith("#"):
            continue
        k, sep, v = line.partition(":")
        if sep != ":":
            continue
        if k in {"aliases", "别名"}:
            clean_v = v.strip()
            if not clean_v or clean_v.startswith("#"):
                alias_list = True
                continue
            try:
                raw = json.loads(clean_v)
                result["aliases"] = (
                    [s for s in raw if isinstance(s, str) and 0 < len(s) <= 160][:32]
                    if isinstance(raw, list)
                    else []
                )
            except ValueError:
                inner = clean_v.split("#", 1)[0].strip().strip("[]")
                parsed_aliases = []
                for item in inner.split(","):
                    val = parse_yaml_scalar(item)
                    if val and len(val) <= 160:
                        parsed_aliases.append(val)
                result["aliases"] = parsed_aliases[:32]
        elif k in ("organization", "组织", "type", "类型"):
            val = parse_yaml_scalar(v)
            if val:
                result["organization" if k in ("organization", "组织") else "type"] = val[:150]
    return result


def body_lines(payload):
    s = payload.decode("utf-8-sig", errors="replace").splitlines()
    start = 0
    if s and s[0].rstrip(" \t") == "---":
        for idx in range(1, len(s)):
            if s[idx].rstrip(" \t") in ("---", "..."):
                start = idx + 1
                break
        else:
            return
    fence = None
    for ix, line in enumerate(s[start:], start=start + 1):
        trimmed = line.strip()
        if trimmed.startswith(("~~~", "```")):
            if fence is None:
                fence = trimmed[:3]
            elif trimmed.startswith(fence):
                fence = None
            continue
        if fence is not None or not trimmed or trimmed.startswith(("<", "![[", "![")):
            continue
        yield ix, trimmed


class _EntityEntry:
    __slots__ = ("stamp", "meta", "header_hash", "seal", "norm_name", "keys")

    def __init__(self, stamp, meta, header_hash, seal, norm_name, keys):
        self.stamp = stamp
        self.meta = meta
        self.header_hash = header_hash
        self.seal = seal
        self.norm_name = norm_name
        self.keys = keys


class _EntityTreeWatch:
    """Exact full-tree Darwin kqueue watch for small vaults (bounded <= 48 FDs).

    Only armed when EVERY directory and EVERY Markdown file in match_folders can be
    watched simultaneously, giving kernel-synchronous detection of in-place writes,
    creates, deletes, renames, hardlinks, and attribute changes with zero staleness.
    """

    def __init__(self):
        self.queue = None
        self.fds = []

    def arm(self, fs, dir_stamps, file_stamps):
        self.close()
        if (
            not hasattr(select, "kqueue")
            or (len(dir_stamps) + len(file_stamps)) > _ENTITY_KQ_MAX_FDS
        ):
            return False
        try:
            kq = select.kqueue()
        except OSError:
            return False
        fds = []
        uid = os.geteuid()
        expected_dev = fs.identity[0]
        try:
            root_fd, root_stat = fs._open_verified_root()
            try:
                root_dev = root_stat.st_dev
                dir_fds = {}
                for rel in dir_stamps:
                    dfd = fs._open_subdir_from(root_fd, root_dev, uid, rel)
                    fds.append(dfd)
                    dir_fds[rel] = dfd
                ev_flag = getattr(os, "O_EVTONLY", FILE_FLAGS) | os.O_NOFOLLOW | os.O_CLOEXEC
                file_fds = {}
                for path in file_stamps:
                    parts = components(path)
                    parent_rel = "/".join(parts[:-1])
                    parent_fd = dir_fds.get(parent_rel)
                    if parent_fd is None:
                        raise OSError("missing parent dir fd")
                    ffd = os.open(parts[-1], ev_flag, dir_fd=parent_fd)
                    fds.append(ffd)
                    file_fds[path] = ffd
                events = [
                    select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=_ENTITY_KQ_FLAGS,
                    )
                    for fd in fds
                ]
                if events:
                    kq.control(events, 0, 0)
                # Close scan->arm TOCTOU window: re-check every dir & file stat AFTER arming kevent.
                for rel, expected_dir_stamp in dir_stamps.items():
                    dst = os.fstat(dir_fds[rel])
                    if (
                        dst.st_dev,
                        dst.st_ino,
                        dst.st_mtime_ns,
                        dst.st_ctime_ns,
                    ) != expected_dir_stamp:
                        raise OSError("dir changed before watch armed")
                for path, expected_file_stamp in file_stamps.items():
                    fst = os.fstat(file_fds[path])
                    if not (
                        stat.S_ISREG(fst.st_mode)
                        and fst.st_dev == expected_dev
                        and fst.st_uid == uid
                        and fst.st_nlink == 1
                        and (
                            fst.st_dev,
                            fst.st_ino,
                            fst.st_size,
                            fst.st_mtime_ns,
                            fst.st_ctime_ns,
                        )
                        == expected_file_stamp[:5]
                    ):
                        raise OSError("file changed before watch armed")
            finally:
                os.close(root_fd)
            self.queue = kq
            self.fds = fds
            return True
        except (OSError, LiveError):
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                kq.close()
            except OSError:
                pass
            return False

    def changed(self):
        if self.queue is None:
            return True
        if not self.fds:
            return False
        try:
            return bool(self.queue.control([], 64, 0))
        except OSError:
            return True

    def close(self):
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        if self.queue is not None:
            try:
                self.queue.close()
            except OSError:
                pass
            self.queue = None

    def __del__(self):
        self.close()


class EntityIndex:
    """In-memory inverted entity index for one (vault_id, root, identity, epoch, match_folders)."""

    def __init__(self):
        self.lock = threading.RLock()
        self.entries = {}
        self.stamps = {}
        self.inverted = {}
        self._watch = _EntityTreeWatch()
        self._fully_watched = False
        self._root_dev_ino = None
        self._dirty = True
        self._initialized = False

    def mark_dirty(self):
        with self.lock:
            self._dirty = True

    def close(self):
        with self.lock:
            self._watch.close()
            self._fully_watched = False
            self._dirty = True
            self._initialized = False
            self.entries.clear()
            self.stamps.clear()
            self.inverted.clear()

    def _remove_path(self, path):
        old = self.entries.pop(path, None)
        self.stamps.pop(path, None)
        if old is not None:
            for key in old.keys:
                bucket = self.inverted.get(key)
                if bucket is not None:
                    bucket.discard(path)
                    if not bucket:
                        self.inverted.pop(key, None)

    def _put_entry(self, path, stamp, raw, seal):
        self._remove_path(path)
        meta = markdown_metadata(path, raw)
        if b"vera_id" in raw:
            meta["document_ids"] = frontmatter_all_vera_ids(raw)
        norm_name = normalize(meta["name"])
        keys = frozenset((norm_name, *(normalize(a) for a in meta["aliases"])))
        entry = _EntityEntry(stamp, meta, fingerprint(raw), seal, norm_name, keys)
        self.entries[path] = entry
        if stamp is not None:
            self.stamps[path] = stamp
        for key in keys:
            bucket = self.inverted.get(key)
            if bucket is None:
                self.inverted[key] = {path}
            else:
                bucket.add(path)

    def sync(self, fs, folders):
        with self.lock:
            if (
                self._initialized
                and self._fully_watched
                and not self._dirty
                and self._root_dev_ino is not None
            ):
                try:
                    fs._verify_root_fast(self._root_dev_ino)
                except LiveError:
                    self.close()
                    raise
                if not self._watch.changed():
                    return "hot"
            mode = "stat" if self._initialized else "cold"
            try:
                (
                    seen_valid,
                    updated,
                    dir_stamps,
                    root_dev_ino,
                    all_md_tracked,
                ) = fs.scan_entity_headers(
                    folders, self.stamps if self._initialized else None
                )
            except (OSError, LiveError):
                self.close()
                raise
            gone = self.entries.keys() - seen_valid
            for path in gone:
                self._remove_path(path)
            for path, stamp, raw, seal in updated:
                self._put_entry(path, stamp, raw, seal)
            self._root_dev_ino = root_dev_ino
            self._initialized = True
            self._dirty = False
            if (
                all_md_tracked
                and len(self.stamps) == len(self.entries)
                and (len(dir_stamps) + len(self.entries)) <= _ENTITY_KQ_MAX_FDS
            ):
                self._fully_watched = self._watch.arm(fs, dir_stamps, self.stamps)
            else:
                if self._fully_watched or self._watch.queue is not None:
                    self._watch.close()
                self._fully_watched = False
            return mode

    def lookup(self, vid, epoch, query):
        match = normalize(query)
        with self.lock:
            paths = self.inverted.get(match)
            if not paths:
                return []
            found = []
            for path in sorted(paths):
                entry = self.entries.get(path)
                if entry is None:
                    continue
                meta = entry.meta
                found.append(
                    {
                        "name": meta["name"],
                        "aliases": list(meta["aliases"]),
                        "organization": meta["organization"],
                        "type": meta["type"],
                        "path": path,
                        "match": "全名" if entry.norm_name == match else "别名",
                        "candidate": opaque(
                            vid, epoch, path, entry.header_hash, entry.seal
                        ),
                    }
                )
            return found


class EntityIndexPool:
    def __init__(self, *, maxsize=16):
        self.lock = threading.Lock()
        self.items = collections.OrderedDict()
        self.maxsize = maxsize
        self.closed = False

    def get(self, vid, root, identity, epoch, match_folders):
        key = (vid, str(root), tuple(identity), epoch, tuple(match_folders))
        evicted = []
        with self.lock:
            if self.closed:
                return EntityIndex()
            idx = self.items.get(key)
            if idx is not None:
                self.items.move_to_end(key)
                return idx
            # Drop stale keys for the same vault (old epoch/root/match_folders).
            for old_key in [k for k in self.items if k[0] == vid]:
                evicted.append(self.items.pop(old_key))
            idx = EntityIndex()
            self.items[key] = idx
            while len(self.items) > self.maxsize:
                _, oldest = self.items.popitem(last=False)
                evicted.append(oldest)
        for old in evicted:
            old.close()
        return idx

    def mark_dirty(self, vid):
        with self.lock:
            targets = [idx for k, idx in self.items.items() if k[0] == vid]
        for idx in targets:
            idx.mark_dirty()

    def drop(self, vid):
        with self.lock:
            obsolete = [self.items.pop(k) for k in tuple(self.items) if k[0] == vid]
        for idx in obsolete:
            idx.close()

    def discard(self, vid, epoch):
        with self.lock:
            obsolete = [
                self.items.pop(k)
                for k in tuple(self.items)
                if k[0] == vid and k[3] == epoch
            ]
        for idx in obsolete:
            idx.close()

    def close(self):
        with self.lock:
            self.closed = True
            obsolete = list(self.items.values())
            self.items.clear()
        for idx in obsolete:
            idx.close()


class VaultQuery:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def _snapshot(self, principal, vid, *, entities=False):
        with self.store.read_transaction(fenced=True) as db:
            v = self.service.grant(db, principal, vid)
            require(not v["paused"], "库连接已暂停", 409)
            if entities:
                from live.obsidian_relations import restricted_documents

                v = {**v, "restricted": restricted_documents(db, principal, v)}
            return v

    @staticmethod
    def _can_use_fast_entity_scan(fs):
        return (
            isinstance(fs, VaultFS)
            and type(fs).walk_md is VaultFS.walk_md
            and type(fs).read_header is VaultFS.read_header
            and type(fs).entity_identity is VaultFS.entity_identity
            and type(fs).folder is VaultFS.folder
            and not (
                {"walk_md", "read_header", "entity_identity", "folder"}
                & fs.__dict__.keys()
            )
        )

    def entities(self, p, vid, query):
        require(
            isinstance(query, str) and 1 <= len(query.strip()) <= 160,
            "请输入实体名称",
            400,
        )
        v = self._snapshot(p, vid)
        require(v["match_folders"], "未授权匹配目录", 403)
        fs = VaultFS(v["root"], v["identity"])
        pool = getattr(self.service, "entity_indexes", None)
        document_ids = {}
        if pool is not None and self._can_use_fast_entity_scan(fs):
            idx = pool.get(
                vid, v["root"], v["identity"], v["epoch"], v["match_folders"]
            )
            # Eviction clears the index, even when the grant is unchanged.
            # Keep the synchronized entries alive until candidates are copied.
            with idx.lock:
                idx.sync(fs, v["match_folders"])
                found = idx.lookup(vid, v["epoch"], query)
                for row in found:
                    path = row["path"]
                    document_ids[path] = idx.entries[path].meta.get("document_ids", ())
        else:
            found = []
            match = normalize(query)
            for path in fs.walk_md(v["match_folders"]):
                try:
                    raw = fs.read_header(path)
                    seal = fs.entity_identity(path)
                except (OSError, LiveError):
                    continue
                meta = markdown_metadata(path, raw)
                if match not in [
                    normalize(meta["name"]),
                    *(normalize(a) for a in meta["aliases"]),
                ]:
                    continue
                document_ids[path] = frontmatter_all_vera_ids(raw)
                found.append(
                    {
                        **meta,
                        "path": path,
                        "match": "全名" if normalize(meta["name"]) == match else "别名",
                        "candidate": opaque(
                            vid, v["epoch"], path, fingerprint(raw), seal
                        ),
                    }
                )
        current = self._snapshot(p, vid, entities=bool(found))
        require(current["epoch"] == v["epoch"], "授权已变化，重新查询", 409)
        restricted = current.get("restricted")
        if restricted:
            from live.obsidian_relations import hidden_document

            found = [row for row in found if not hidden_document(
                {"path": row["path"], "document_ids": document_ids[row["path"]]}, restricted
            )]
        return {"candidates": found, "ambiguous": len(found) != 1, "epoch": v["epoch"]}

    def bind(self, p, mid, vid, value):
        require(
            isinstance(value, dict)
            and {"query", "candidate", "expected_epoch"}
            <= set(value)
            <= {"query", "candidate", "expected_epoch", "scope"}
            and value.get("scope", "meeting") in ("meeting", "reusable"),
            "绑定参数无效",
            400,
        )
        obj = self.entities(p, vid, value["query"])
        choice = next(
            (r for r in obj["candidates"] if r["candidate"] == value["candidate"]), None
        )
        require(
            choice is not None and obj["epoch"] == value["expected_epoch"],
            "候选或目录授权已变更",
            409,
        )
        with self.store.transaction() as db:
            self.service.wb._meeting(db, p, mid)
            v = self.service.grant(db, p, vid)
            require(v["epoch"] == obj["epoch"], "授权已变化", 409)
            from live.obsidian_relations import accessible

            accessible(self.service, db, p, mid, v)
            fs = VaultFS(v["root"], v["identity"])
            if self._can_use_fast_entity_scan(fs):
                raw_header, physical = fs.read_header_and_identity(choice["path"])
            else:
                physical = fs.entity_identity(choice["path"])
                raw_header = fs.read_header(choice["path"])
            require(
                opaque(
                    vid,
                    v["epoch"],
                    choice["path"],
                    fingerprint(raw_header),
                    physical,
                )
                == value["candidate"],
                "在确认时文件发生变化，请重新选择",
                409,
            )
            ident = physical[:2]
            rid = opaque(vid, mid, normalize(value["query"]))
            if value.get("scope", "meeting") != "reusable":
                db.execute(
                    "DELETE FROM records WHERE kind='wb_obsidian_binding' "
                    "AND json_extract(data,'$.vault_id')=? "
                    "AND json_extract(data,'$.source_binding')=? "
                    "AND json_extract(data,'$.source_binding') IS NOT NULL",
                    (vid, rid),
                )
            self.store._put(
                db,
                REL,
                rid,
                {
                    **tags(p),
                    "meeting_id": mid,
                    "vault_id": vid,
                    "id": rid,
                    "document_ids": sorted(frontmatter_all_vera_ids(raw_header)),
                    "path": choice["path"],
                    "entity": choice["name"],
                    "scope": value.get("scope", "meeting"),
                    "identity": ident,
                    "object_key": physical,
                },
            )
        return {
            "id": rid,
            "path": choice["path"],
            "scope": value.get("scope", "meeting"),
        }

    def unbind(self, p, mid, vid, rid):
        with self.store.transaction() as db:
            self.service.wb._meeting(db, p, mid)
            self.service.grant(db, p, vid)
            record = self.store._get(db, REL, rid)
            require(
                record["owner"] == p["id"]
                and record["meeting_id"] == mid
                and record["vault_id"] == vid,
                "绑定不存在",
                404,
            )
            db.execute(
                "DELETE FROM records WHERE kind='wb_obsidian_binding' "
                "AND json_extract(data,'$.vault_id')=? "
                "AND json_extract(data,'$.source_binding')=? "
                "AND json_extract(data,'$.source_binding') IS NOT NULL",
                (vid, rid),
            )
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (REL, rid))
        return {"removed": True}

    def search(self, p, vid, query, purpose, explicit, *, limit=25, cursor=0):
        require(
            isinstance(query, str) and 1 <= len(query.strip()) <= 128,
            "请输入搜索词",
            400,
        )
        require(
            isinstance(purpose, str) and purpose in USE and explicit is True,
            "本次未明确请求检索",
            403,
        )
        require(type(cursor) is int and 0 <= cursor <= 1_000_000, "分页参数无效", 400)
        with self.store.read_transaction(fenced=True) as db:
            v = self.service.grant(db, p, vid)
            require(not v["paused"], "库连接已暂停", 409)
            require(
                v["read_folders"] and purpose in v["purposes"],
                "未授权该目录正文或本次用途",
                403,
            )
            from live.obsidian_vault import load_artifact_suppression

            _, known, knownlines, denied = load_artifact_suppression(
                self.service, db, p, v
            )
        fs = VaultFS(v["root"], v["identity"])

        last_ver = None
        last_ts = 0.0
        calls_since_full = 0

        def full_authorized():
            nonlocal last_ver, last_ts, calls_since_full
            ver = self.store.write_version
            require(
                self._snapshot(p, vid)["epoch"] == v["epoch"],
                "授权已变化，结果已丢弃",
                409,
            )
            last_ver = ver
            last_ts = time.monotonic()
            calls_since_full = 0

        def authorized():
            nonlocal calls_since_full
            if (
                self.store.write_version != last_ver
                or calls_since_full >= 256
                or (time.monotonic() - last_ts) >= 0.15
            ):
                full_authorized()
                return
            calls_since_full += 1

        authorized.strict = full_authorized

        try:
            index = self.service.indexes.get(vid, v["epoch"], authorize=full_authorized)
            result = index.page(
                fs,
                v["read_folders"],
                known,
                knownlines,
                authorized,
                query,
                limit=limit,
                cursor=cursor,
                denied=denied,
            )
            if result is not None:
                return self.decorate(p, v, purpose, result)
        except sqlite3.OperationalError:
            # Build lacks FTS5 or the local transient index was unavailable. Never send the query anywhere.
            pass
        keys = features(query)
        hits = []
        ignored = 0
        for path in fs.walk_md(v["read_folders"]):
            authorized()
            try:
                data, _ = fs.read(path)
                if denied.page(data):
                    continue
            except (OSError, LiveError):
                ignored += 1
                continue
            is_generated = path in known or is_vera_generated_header(data)
            for line, text in body_lines(data):
                if denied.line(text):
                    continue
                t = normalize(text)
                relevance = score(query, keys, path, text)
                if relevance <= 0:
                    continue
                h = fingerprint(t.encode())
                same_line = h in knownlines
                source = (
                    "Vera 生成内容（非独立证据）"
                    if same_line
                    else "笔记记录（来源待核）"
                    if is_generated
                    else "笔记记录"
                )
                rank = (-relevance, path, line)
                hits.append(
                    (
                        rank,
                        {
                            "path": path,
                            "line": line,
                            "text": text[:1600],
                            "source": source,
                            "independent_evidence": False,
                            "digest": h,
                        },
                    )
                )
        # Re-read selected rows against the same content, scope and grant. Do not revive stale hits.
        hits.sort(key=lambda item: item[0])
        checked = []
        seen = set()
        page = []
        for _, hit in hits:
            if hit["digest"] not in seen:
                seen.add(hit["digest"])
                checked.append(hit)
        for hit in checked[cursor : cursor + limit]:
            try:
                now, _ = fs.read(hit["path"])
                if denied.page(now):
                    continue
                lines = dict(body_lines(now))
                current = lines.get(hit["line"], "")
                if fingerprint(normalize(current).encode()) == hit["digest"]:
                    page.append({k: x for k, x in hit.items() if k != "digest"})
            except (OSError, LiveError):
                pass
        full_authorized()
        return self.decorate(
            p,
            v,
            purpose,
            {
                "results": page,
                "next_cursor": cursor + limit
                if cursor + limit < len(checked)
                else None,
                "ignored": ignored,
                "source": "本机逐段检索",
                "cloud_used": False,
                "total": len(checked),
            },
        )

    def decorate(self, p, v, purpose, data):
        for hit in data["results"]:
            line_hash = fingerprint(hit["text"].encode())
            block = opaque(
                v["id"], v["epoch"], purpose, hit["path"], hit["line"], line_hash
            )
            hit.update(
                kind="vault_passage",
                vault_lineage={
                    "vault_id": v["id"],
                    "epoch": v["epoch"],
                    "purpose": purpose,
                    "block_id": block,
                    "digest": line_hash,
                },
            )
        # Both the FTS and file fallback may have finished just before a
        # revocation. Do not hand off either page under an old grant.
        shares = self.service.shares
        with shares.registering_hits():
            current = self._snapshot(p, v["id"])
            require(
                current["epoch"] == v["epoch"]
                and current["read_folders"]
                and current["read_folders"] == v["read_folders"]
                and purpose in current["purposes"],
                "授权已变化，结果已丢弃",
                409,
            )
            for hit in data["results"]:
                shares.remember(p, v, purpose, hit)
            return data
