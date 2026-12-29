"""Explicit owner selections. Never edit a target note or auto-link an ambiguous name."""

import json
from live.obsidian_files import (
    VaultFS,
    fingerprint,
    frontmatter_all_scalars,
    frontmatter_all_vera_ids,
    frontmatter_vera_id,
)
from live.obsidian_render import opaque
from live.obsidian_vault import ART, REL, EXCLUDE, artifact_allowed, scoped, tags
from live.store import LiveError, WB_OBS_BIND_REUSABLE_WHERE, require

RELATION = {
    "same_topic": "同主题",
    "continues": "延续",
    "corrects": "修正",
    "conflicts": "冲突",
}


def enclosed(folders, path):
    return any(path.startswith(f + "/") for f in folders)


def restricted_documents(db, p, v):
    """Private exports cannot become public links via ordinary entity matching."""
    from live.obsidian_suppression import load

    rows = db.execute(
        "SELECT id, json_extract(data,'$.path'), json_extract(data,'$.kind'), json_extract(data,'$.meeting_id') "
        "FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
        "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=? "
        "AND (json_extract(data,'$.draft') OR json_extract(data,'$.document_token') IS NOT NULL)",
        (ART, p["project_id"], p["id"], v["id"]),
    )
    documents = [{"id": aid, "meeting_id": mid, "kind": kind, "path": path, "draft": True}
                 for aid, path, kind, mid in rows]
    denied = load(db, p, v, documents)
    hidden = set()
    for item in documents:
        if not artifact_allowed(v, item) or denied.has("page", item["id"]):
            hidden.update((item["id"], item["path"]))
    return hidden, denied


def hidden_document(r, restricted):
    hidden, denied = restricted
    return (r["path"] in hidden or r.get("artifact") in hidden
            or any(aid in hidden or denied.has("page", aid) for aid in r.get("document_ids", ())))


def accessible(s, db, p, mid, v):
    m = s.wb._meeting(db, p, mid)
    require(
        m["project_id"] == p["project_id"] and m["state"] == "ended",
        "该历史会议当前不可用",
        404,
    )
    r = db.execute(
        "SELECT data FROM records WHERE kind=? AND id=?",
        (EXCLUDE, opaque(v["id"], mid)),
    ).fetchone()
    require(not r or not json.loads(r[0]).get("excluded"), "本场已排除", 403)
    return m


def live(s, db, p, v, r, restricted=None):
    if (
        not v["match_folders"]
        or not enclosed(v["match_folders"], r["path"])
        or not r.get("identity")
        or r["owner"] != p["id"]
        or r["project_id"] != p["project_id"]
        or v["paused"]
    ):
        return False
    if hidden_document(r, restricted if restricted is not None else restricted_documents(db, p, v)):
        return False
    try:
        for mid in {r["meeting_id"], r.get("source_mid", r["meeting_id"])}:
            accessible(s, db, p, mid, v)
        if r.get("source_binding"):
            src = s.store._get(db, REL, r["source_binding"])
            require(
                src.get("scope") == "reusable"
                and src.get("identity") == r["identity"]
                and src.get("path") == r["path"],
                "原始通用授权已变化",
                403,
            )
        if r.get("relation"):
            a = s.store._get(db, ART, r["artifact"])
            require(
                artifact_allowed(v, a)
                and a["owner"] == p["id"] and a["project_id"] == p["project_id"]
                and a["vault_id"] == v["id"]
                and a["state"] == "written"
                and a["meeting_id"] == r["source_mid"]
                and a["path"] == r["path"],
                "历史页不可用",
                403,
            )
        identity = VaultFS(v["root"], v["identity"]).entity_identity(r["path"])
        return identity[:2] == r["identity"] and (
            not r.get("object_key") or identity == r["object_key"]
        )
    except (LiveError, OSError):
        return False


def view(r, ok=True):
    return {
        "id": r["id"],
        "entity": r["entity"],
        "path": r["path"],
        "scope": r.get("scope", "meeting"),
        "active": ok,
        "can_rebind": not (r.get("relation") or r.get("source_binding")),
        "relation": r.get("relation"),
    }


def bindings(s, p, mid, vid):
    with s.store.read_transaction(fenced=True) as db:
        v = s.grant(db, p, vid)
        accessible(s, db, p, mid, v)
        own = []
        reusable = []
        restricted = restricted_documents(db, p, v)
        own_rows = db.execute(
            "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?"
            " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
            " AND json_extract(data,'$.vault_id')=?",
            (REL, mid, p["project_id"], p["id"], vid),
        ).fetchall()
        own_rows.sort(key=lambda row: row[0])
        for _, raw in own_rows:
            r = json.loads(raw)
            if hidden_document(r, restricted):
                continue
            if r.get("source_mid") and r["source_mid"] != mid:
                try:
                    accessible(s, db, p, r["source_mid"], v)
                except LiveError:
                    continue
            own.append(view(r, live(s, db, p, v, r, restricted)))
        reusable_rows = db.execute(
            f"SELECT data FROM records WHERE {WB_OBS_BIND_REUSABLE_WHERE}"
            " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
            " AND json_extract(data,'$.vault_id')=? ORDER BY id",
            (p["project_id"], p["id"], vid),
        ).fetchall()
        for (raw,) in reusable_rows:
            r = json.loads(raw)
            if r["meeting_id"] != mid and live(s, db, p, v, r, restricted):
                reusable.append(view(r))
        return {"items": own, "reusable": reusable, "epoch": v["epoch"]}


def apply(s, p, mid, vid, rid, expected):
    with s.store.transaction() as db:
        v = s.grant(db, p, vid)
        accessible(s, db, p, mid, v)
        src = s.store._get(db, REL, rid)
        require(
            expected == v["epoch"]
            and src["vault_id"] == vid
            and src["meeting_id"] != mid
            and src.get("scope") == "reusable"
            and live(s, db, p, v, src),
            "原绑定或授权已过期",
            409,
        )
        key = opaque(vid, mid, src["id"])
        r = {
            **src,
            "id": key,
            "meeting_id": mid,
            "scope": "meeting",
            "source_mid": src["meeting_id"],
            "source_binding": rid,
        }
        s.store._put(db, REL, key, r)
        return view(r)


def _newest(db, p, v, mid):
    vid = v["id"]
    allowed_kinds = [k for k in ("minutes", "personal") if k in v["outputs"]]
    if not allowed_kinds:
        return {}
    placeholders = ",".join("?" for _ in allowed_kinds)
    newest = {}
    rows = db.execute(
        "SELECT id, json_extract(data,'$.meeting_id'), json_extract(data,'$.kind'), "
        "json_extract(data,'$.path'), json_extract(data,'$.clock'), "
        "json_extract(data,'$.rev'), CASE WHEN json_type(data,'$.file_id')='array' "
        "THEN json_extract(data,'$.file_id') END, "
        "json_extract(data,'$.draft'), json_extract(data,'$.document_token') "
        "FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
        "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=? "
        f"AND json_extract(data,'$.state')='written' "
        f"AND json_extract(data,'$.kind') IN ({placeholders}) "
        "AND json_extract(data,'$.meeting_id')!=?",
        (ART, p["project_id"], p["id"], vid, *allowed_kinds, mid),
    )
    folders = v["match_folders"]
    for aid, other, kind, path, clock, rev, file_id_raw, draft, token in rows:
        if not isinstance(path, str) or not enclosed(folders, path):
            continue
        if not artifact_allowed(v, {"kind": kind, "draft": draft, "document_token": token, "state": "written"}):
            continue
        old = newest.get(other)
        if old is None or (clock, rev, kind == "minutes") > (
            old["clock"],
            old["rev"],
            old["kind"] == "minutes",
        ):
            file_id = json.loads(file_id_raw) if file_id_raw is not None else None
            newest[other] = {
                "id": aid,
                "meeting_id": other,
                "kind": kind,
                "path": path,
                "clock": clock,
                "rev": rev,
                "file_id": file_id,
            }
    return newest


def history(s, p, mid, vid, q):
    require(
        isinstance(q, str) and 0 < len(q.strip()) <= 100,
        "请输入历史会议标题或主题关键词",
        400,
    )
    with s.store.read_transaction(fenced=True) as db:
        v = s.grant(db, p, vid)
        accessible(s, db, p, mid, v)
        require(
            v["match_folders"] and not v["paused"] and v["enabled"],
            "未允许历史页的元数据匹配",
            403,
        )
        newest = _newest(db, p, v, mid)
        if not newest:
            return {"candidates": [], "epoch": v["epoch"]}
        sources = list(newest.keys())
        ex_ids = {opaque(vid, src): src for src in sources}
        excluded_mids = set()
        ex_id_list = list(ex_ids)
        for offset in range(0, len(ex_id_list), 400):
            chunk = ex_id_list[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for eid, is_ex in db.execute(
                f"SELECT id, json_extract(data,'$.excluded') FROM records "
                f"WHERE kind=? AND id IN ({placeholders})",
                (EXCLUDE, *chunk),
            ):
                if is_ex:
                    excluded_mids.add(ex_ids[eid])
        candidate_sources = [src for src in sources if src not in excluded_mids]
        titles = {}
        for offset in range(0, len(candidate_sources), 400):
            chunk = candidate_sources[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for m_id, title in db.execute(
                f"SELECT id, json_extract(data,'$.title') FROM records "
                f"WHERE kind='wb_meeting' AND id IN ({placeholders}) "
                "AND json_extract(data,'$.project_id')=? "
                "AND json_extract(data,'$.state')='ended'",
                (*chunk, p["project_id"]),
            ):
                titles[m_id] = title
        found = []
        fs = VaultFS(v["root"], v["identity"])
        q_folded = q.casefold()
        for source, a in newest.items():
            title = titles.get(source)
            if not isinstance(title, str) or q_folded not in title.casefold():
                continue
            try:
                if list(fs.file_stamp(a["path"])[:2]) != a["file_id"]:
                    continue
            except (LiveError, OSError):
                continue
            token = opaque(
                vid, v["epoch"], mid, source, a["id"], a["path"], a["file_id"]
            )
            found.append(
                {
                    "candidate": token,
                    "title": title,
                    "path": a["path"],
                    "source": source,
                    "artifact": a["id"],
                }
            )
        return {"candidates": found, "epoch": v["epoch"]}


def bind_history(s, p, mid, vid, v):
    require(v["relation"] in RELATION, "关系类型无效", 400)
    # Opaque choices do not grant lookup of a different meeting or an arbitrary user-supplied path.
    with s.store.transaction() as db:
        grant = s.grant(db, p, vid)
        accessible(s, db, p, mid, grant)
        require(
            grant["epoch"] == v["expected_epoch"] and not grant["paused"],
            "授权已变化",
            409,
        )
        chosen = None
        for a in _newest(db, p, grant, mid).values():
            token = opaque(
                vid,
                grant["epoch"],
                mid,
                a["meeting_id"],
                a["id"],
                a["path"],
                a.get("file_id"),
            )
            if token != v["candidate"]:
                continue
            m = accessible(s, db, p, a["meeting_id"], grant)
            r = {
                "id": opaque(vid, mid, a["meeting_id"], v["relation"]),
                **tags(p),
                "meeting_id": mid,
                "source_mid": a["meeting_id"],
                "artifact": a["id"],
                "vault_id": vid,
                "path": a["path"],
                "identity": a["file_id"],
                "entity": m["title"],
                "scope": "meeting",
                "relation": v["relation"],
            }
            if live(s, db, p, grant, r):
                chosen = r
        require(chosen, "历史页不存在或不可访问", 409)
        s.store._put(db, REL, chosen["id"], chosen)
        return view(chosen)


def move_binding(s, p, mid, vid, rid, inp, query):
    require(inp["confirmed"] is True, "移动后须明确选择原文件", 400)
    candidates = query.entities(p, vid, inp["query"])
    chosen = next(
        (r for r in candidates["candidates"] if r["candidate"] == inp["candidate"]),
        None,
    )
    require(chosen, "已选文件不可用", 409)
    with s.store.transaction() as db:
        v = s.grant(db, p, vid)
        accessible(s, db, p, mid, v)
        r = s.store._get(db, REL, rid)
        require(
            not r.get("relation")
            and not r.get("source_binding")
            and r["owner"] == p["id"]
            and r["project_id"] == p["project_id"]
            and r["vault_id"] == vid
            and r["meeting_id"] == mid
            and v["epoch"] == inp["expected_epoch"] == candidates["epoch"],
            "绑定、会议或范围不相符",
            409,
        )
        fs = VaultFS(v["root"], v["identity"])
        ident = list(fs.file_stamp(chosen["path"])[:2])
        require(
            r.get("object_key")
            and r["object_key"][-1] is not None
            and r["object_key"] == fs.entity_identity(chosen["path"])
            and r["identity"] == ident
            and chosen["path"] != r["path"],
            "同名不能证明是原对象；请核对并新建绑定",
            409,
        )
        r.update(path=chosen["path"], entity=chosen["name"])
        s.store._put(db, REL, rid, r)
        return view(r)


_NATIVE_HEADER_METHODS = {
    name: getattr(VaultFS, name)
    for name in ("walk_md", "read_header", "file_stamp", "folder")
}


def _moved_note_headers(fs, folders):
    if isinstance(fs, VaultFS) and all(
        getattr(type(fs), name) is original and name not in vars(fs)
        for name, original in _NATIVE_HEADER_METHODS.items()
    ):
        _, scanned, _, _, _ = fs.scan_entity_headers(folders)
        for path, _stamp, header, seal in scanned:
            yield path, header, seal[:2]
    else:
        for path in fs.walk_md(folders):
            try:
                header = fs.read_header(path)
            except (LiveError, OSError):
                continue
            yield path, header, None


def moved_note(s, p, mid, vid, aid, inp=None):
    with (
        s.store.transaction()
        if inp is not None
        else s.store.read_transaction(fenced=True)
    ) as db:
        v = s.grant(db, p, vid)
        accessible(s, db, p, mid, v)
        a = s.store._get(db, ART, aid)
        require(
            a["owner"] == p["id"]
            and a["project_id"] == p["project_id"]
            and a["vault_id"] == vid
            and a["meeting_id"] == mid
            and a["state"] == "written"
            and a["kind"] != "audio"
            and artifact_allowed(v, a)
            and v["match_folders"],
            "没有该页和元数据重连许可",
            403,
        )
        fs = VaultFS(v["root"], v["identity"])
        candidates = []
        matched_paths = []
        for path, header, identity in _moved_note_headers(fs, v["match_folders"]):
            if aid not in frontmatter_all_vera_ids(header):
                continue
            matched_paths.append(path)
            if frontmatter_vera_id(header) != aid:
                continue
            if identity is None:
                try:
                    identity = list(fs.file_stamp(path)[:2])
                except (LiveError, OSError):
                    continue
            token = opaque(vid, v["epoch"], aid, path, identity, fingerprint(header))
            candidates.append(
                {
                    "path": path,
                    "candidate": token,
                    "same_object": identity == a["file_id"],
                    "same_path": path == a["path"],
                    "atomic_saved": path == a["path"] and identity != a["file_id"],
                    "_identity": identity,
                }
            )
        if len(matched_paths) > 1:
            visible = [
                {k: val for k, val in c.items() if k != "_identity"}
                for c in candidates
            ]
            seen_paths = {c["path"] for c in visible}
            for path in matched_paths:
                if path not in seen_paths:
                    visible.append(
                        {
                            "path": path,
                            "candidate": "",
                            "same_object": False,
                            "same_path": path == a["path"],
                            "atomic_saved": False,
                        }
                    )
            if inp is None:
                return {
                    "candidates": visible,
                    "epoch": v["epoch"],
                    "original_path": a["path"],
                }
            raise LiveError("存在同页副本、不是原对象或授权已变化，未重连", 409)
        if inp is None:
            return {
                "candidates": [
                    {k: val for k, val in c.items() if k != "_identity"}
                    for c in candidates
                ],
                "epoch": v["epoch"],
                "original_path": a["path"],
            }
        require(
            inp["confirmed"] is True
            and v["epoch"] == inp["expected_epoch"]
            and len(candidates) == 1
            and candidates[0]["candidate"] == inp["candidate"],
            "存在同页副本、不是原对象或授权已变化，未重连",
            409,
        )
        cand = candidates[0]
        selected = cand["path"]
        if cand["same_object"]:
            require(selected != a["path"], "原页没有移动", 409)
            data, _ = fs.read(selected, expected=a["file_id"])
            same = fingerprint(data) == a["hash"]
            require(
                same or inp.get("confirm_edits") is True,
                "检测到库内编辑，须再次明确保留编辑后重连",
                409,
            )
            old = a["path"]
            a["path"] = selected
            for anchor in a.get("anchors", {}).values():
                if anchor.get("path") == old:
                    anchor["path"] = selected
            s.store._put(db, ART, aid, a)
            return {"path": selected, "edited": not same, "id": aid}
        require(
            cand["same_path"],
            "存在同页副本、不是原对象或授权已变化，未重连",
            409,
        )
        # Pin exact scanned identity to close TOCTOU window, and verify vera_series.
        data, new_identity = fs.read(selected, expected=cand["_identity"])
        series_vals = frontmatter_all_scalars(
            data, "vera_series", allow_unclosed=False
        )
        require(
            frontmatter_vera_id(data) == aid
            and (
                len(series_vals) == 0
                or (
                    len(series_vals) == 1
                    and (not a.get("series") or series_vals[0] == a["series"])
                )
            ),
            "存在同页副本、不是原对象或授权已变化，未重连",
            409,
        )
        require(
            inp.get("confirm_edits") is True,
            "检测到库内编辑，须再次明确保留编辑后重连",
            409,
        )
        a["file_id"] = new_identity
        s.store._put(db, ART, aid, a)
        return {"path": selected, "edited": True, "id": aid}


def projected(s, db, p, mid, v):
    own_rows = scoped(db, REL, p, v["id"], meeting_id=mid)
    if not own_rows:
        return []
    restricted = restricted_documents(db, p, v)
    own_live = [row for row in own_rows if live(s, db, p, v, row, restricted)]
    if not own_live:
        return []
    target_map = {row["id"]: row for row in own_live}
    out = []
    remaining = len(target_map)
    for i, (rid,) in enumerate(
        db.execute(
            "SELECT id FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
            "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=?",
            (REL, p["project_id"], p["id"], v["id"]),
        )
    ):
        row = target_map.get(rid)
        if row is not None:
            out.append(
                {
                    "order": i + 1,
                    "path": row["path"],
                    "label": RELATION.get(row.get("relation"), "关联"),
                }
            )
            remaining -= 1
            if remaining == 0:
                break
    return out
