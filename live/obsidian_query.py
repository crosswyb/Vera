"""Local-only explicit lookup. No network, model tools, attachment fetch or note execution."""

import json
import sqlite3
import time
import unicodedata
from live.obsidian_relevance import features, score
from pathlib import PurePosixPath

from live.obsidian_files import (
    VaultFS,
    fingerprint,
    is_vera_generated_header,
    parse_yaml_scalar,
    split_frontmatter,
)
from live.obsidian_render import opaque
from live.obsidian_vault import ART, REL, USE, scoped, tags
from live.store import LiveError, require


def normalize(s):
    return unicodedata.normalize("NFKC", s).casefold().strip()


def markdown_metadata(name, data):
    # Only bounded header metadata. Do not expose Markdown body as aliases or properties.
    result = {
        "name": PurePosixPath(name).stem,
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


class VaultQuery:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def _snapshot(self, principal, vid):
        with self.store.read_transaction(fenced=True) as db:
            v = self.service.grant(db, principal, vid)
            require(not v["paused"], "库连接已暂停", 409)
            return v

    def entities(self, p, vid, query):
        require(
            isinstance(query, str) and 1 <= len(query.strip()) <= 160,
            "请输入实体名称",
            400,
        )
        v = self._snapshot(p, vid)
        require(v["match_folders"], "未授权匹配目录", 403)
        fs = VaultFS(v["root"], v["identity"])
        found = []
        for path in fs.walk_md(v["match_folders"]):
            try:
                raw = fs.read_header(path)
                seal = fs.entity_identity(path)
            except (OSError, LiveError):
                continue
            meta = markdown_metadata(path, raw)
            match = normalize(query)
            if match not in [
                normalize(meta["name"]),
                *(normalize(a) for a in meta["aliases"]),
            ]:
                continue
            found.append(
                {
                    **meta,
                    "path": path,
                    "match": "全名" if normalize(meta["name"]) == match else "别名",
                    "candidate": opaque(vid, v["epoch"], path, fingerprint(raw), seal),
                }
            )
        require(
            self._snapshot(p, vid)["epoch"] == v["epoch"], "授权已变化，重新查询", 409
        )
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
            physical = fs.entity_identity(choice["path"])
            require(
                opaque(
                    vid,
                    v["epoch"],
                    choice["path"],
                    fingerprint(fs.read_header(choice["path"])),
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
                    "DELETE FROM records WHERE kind=? AND json_extract(data,'$.source_binding')=? AND json_extract(data,'$.vault_id')=?",
                    (REL, rid, vid),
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
                "DELETE FROM records WHERE kind=? AND json_extract(data,'$.source_binding')=? AND json_extract(data,'$.vault_id')=?",
                (REL, rid, vid),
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
            records = scoped(db, ART, p, vid)
            from live.obsidian_suppression import load

            denied = load(db, p, v, records)
            known = {r["path"]: r for r in records if r["state"] == "written"}
            knownlines = {h for r in records for h in r.get("line_hashes", [])}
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
            index = self.service.indexes.get(vid, v["epoch"])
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
            self.service.shares.remember(p, v, purpose, hit)
        return data
