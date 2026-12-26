"""Derive bounded, evidenced knowledge candidates; never promote a note to independent fact."""

from urllib.parse import urlsplit
import collections
import json
import threading
import time
import unicodedata

from live.obsidian_render import opaque
from live.obsidian_vault import KNOW, VaultService, scoped, tags
from live.store import LiveError, database_files_signature, require


TYPES = {
    "verification": "查证知识",
    "method": "工作方法",
    "definition": "概念",
    "principle": "原则",
}
MODES = {"off", "confirm", "auto"}


def safe_source(url):
    if not isinstance(url, str):
        return False
    try:
        u = urlsplit(url)
        return (
            u.scheme in {"http", "https"}
            and bool(u.hostname)
            and not u.username
            and not u.password
        )
    except ValueError:
        return False


def derive(proj):
    result = {}
    for lst in proj.get("sections", {}).values():
        for f in lst:
            kind = f.get("kind")
            if kind not in TYPES or not f.get("id") or f["id"] in result:
                continue
            refs = [
                s
                for s in f.get("source_refs", [])
                if s.get("segment_id") and s.get("revision") and not s.get("disputed")
            ]
            fields = f.get("fields", {})
            scope = (
                fields.get("scope")
                or (
                    ("仅对应问题：" + fields["question"])
                    if kind == "verification" and fields.get("question")
                    else ""
                )
                or ""
            )
            title = f.get("topic") or fields.get("subject") or f.get("text", "")[:54]
            reasons = []
            if not refs:
                reasons.append("缺少可定位原话")
            if f.get("status") in ("proposed", "superseded", "cancelled", "disputed"):
                reasons.append("尚未确定或已变更")
            if not scope:
                reasons.append("适用范围不明")
            if kind == "method" and not (
                fields.get("sequence") and fields.get("condition")
            ):
                reasons.append("步骤或前提不全")
            if kind == "principle" and not (
                fields.get("condition") or fields.get("exclusion")
            ):
                reasons.append("缺少适用约束")
            urls = [
                {
                    "url": x["url"],
                    "accessed_at": x.get("retrieved_at") or x.get("accessed_at"),
                }
                for x in (f.get("verified_sources") or f.get("external_sources") or [])
                if isinstance(x, dict)
                and safe_source(x.get("url"))
                and (x.get("retrieved_at") or x.get("accessed_at"))
            ]
            if kind == "verification" and not urls:
                reasons.append("缺少有日期的独立外部来源")
            gist = f.get("text", "").strip()
            if not gist:
                reasons.append("缺少结论")
            payload = {
                "id": f["id"],
                "type": kind,
                "title": title,
                "body": gist,
                "scope": scope,
                "limitation": fields.get("limitation"),
                "reason": fields.get("reason") or "会上未说明。",
                "steps": fields.get("sequence"),
                "condition": fields.get("condition"),
                "exclusion": fields.get("exclusion"),
                "evidence_count": len(refs),
                "eligible": not reasons,
                "reason_label": "；".join(reasons),
                "source_refs": refs,
                "external_sources": urls,
            }
            payload["source_hash"] = opaque(payload)
            result[f["id"]] = payload
    return result


def canonical(x):
    if isinstance(x, str):
        s = x if x.isascii() else unicodedata.normalize("NFKC", x)
        return " ".join(s.casefold().split())
    if isinstance(x, dict):
        return {k: canonical(v) for k, v in sorted(x.items())}
    if isinstance(x, list):
        return [canonical(v) for v in x]
    return x


def _build_compare_index(existing, active):
    by_exact = {}
    accepted_by_mf = {}
    for r in existing:
        exact_key = (r["meeting_id"], r["fact_id"], r["source_hash"])
        if exact_key not in by_exact:
            by_exact[exact_key] = r
        if r.get("state") == "accepted":
            accepted_by_mf.setdefault((r["meeting_id"], r["fact_id"]), []).append(r)
    active_by_type_topic = {}
    active_ids = set()
    for entry in active:
        r, _, _ = entry
        active_ids.add(r["id"])
        active_by_type_topic.setdefault((r["type"], canonical(r["topic"])), []).append(
            entry
        )
    return {
        "by_exact": by_exact,
        "accepted_by_mf": accepted_by_mf,
        "active_by_type_topic": active_by_type_topic,
        "active_ids": active_ids,
    }


def semantics(item):
    # Source IDs, links, authors and lookalike titles are not knowledge equality.
    return opaque(
        item["type"],
        *[
            canonical(item.get(k))
            for k in (
                "title",
                "body",
                "reason",
                "steps",
                "condition",
                "exclusion",
                "limitation",
            )
        ],
    )


def group_id(vid, it, scope):
    return opaque(
        "kb-v1",
        vid,
        it["type"],
        canonical(it["title"]),
        canonical(scope),
        semantics(it),
    )


def _clone_json(value):
    t = type(value)
    if t is dict:
        return {k: _clone_json(v) for k, v in value.items()}
    if t is list:
        return [_clone_json(v) for v in value]
    return value


def _clone_active(items):
    return [(_clone_json(r), _clone_json(f), title) for r, f, title in items]


class _KnowledgeActiveCache:
    """Bounded, thread-safe LRU cache storing deep-isolated Knowledge.active() snapshots."""

    def __init__(self, *, maxsize=64, max_bytes=16 * 1024 * 1024):
        self._lock = threading.Lock()
        self._items = collections.OrderedDict()
        self._sizes = {}
        self._total_bytes = 0
        self._maxsize = maxsize
        self._max_bytes = max_bytes

    def get(self, key):
        with self._lock:
            payload = self._items.get(key)
            if payload is None:
                return None
            self._items.move_to_end(key)
            return payload

    def put(self, key, items, size_estimate):
        if size_estimate > self._max_bytes:
            return
        snapshot = tuple(_clone_active(items))
        with self._lock:
            old_size = self._sizes.pop(key, None)
            if old_size is not None:
                self._items.pop(key, None)
                self._total_bytes -= old_size
            self._items[key] = snapshot
            self._sizes[key] = size_estimate
            self._total_bytes += size_estimate
            while (
                len(self._items) > self._maxsize
                or self._total_bytes > self._max_bytes
            ) and self._items:
                old_k, _ = self._items.popitem(last=False)
                self._total_bytes -= self._sizes.pop(old_k, 0)

    def clear(self):
        with self._lock:
            self._items.clear()
            self._sizes.clear()
            self._total_bytes = 0


def _is_cacheable_projection(service):
    if (
        type(service)._project_minutes is not VaultService._project_minutes
        or "_project_minutes" in service.__dict__
    ):
        return False
    fn = getattr(service, "minutes", None)
    if fn is None:
        return False
    if getattr(fn, "_vera_db_backed_projection", False):
        return True
    return (
        getattr(fn, "__module__", None) == "live.minutes_service"
        and getattr(fn, "__name__", None) == "project"
    )


def _active_witness_token(store, db):
    fence = getattr(store, "_minutes_restore_fence", None)
    return fence.token(db) if fence is not None else None


def _active_speaker_fence_sig(store, db):
    if getattr(store, "_speaker_restore_fence", None) is not None:
        from live.speaker_restore_fence import speaker_state_current

        return int(bool(speaker_state_current(store, db)))
    return 1


def _active_cache_probe(service, db, p, v):
    cache = getattr(service, "_knowledge_active_cache", None)
    if cache is None:
        return None
    store = service.store
    from live.minutes_restore import check_current

    # Always enforce the restore fence before touching or returning any cached snapshot.
    check_current(store, db)
    tx_ctx = getattr(store, "tx_cache_context", None)
    info = tx_ctx(db) if tx_ctx else None
    if info is None:
        return None
    clean, entry_wv, entry_files = info
    if not clean:
        return None
    cur_wv = store.sync_external_version()
    if cur_wv != entry_wv or store.write_version != entry_wv:
        return None
    db_path = store._resolved_path
    files = database_files_signature(db_path)
    if files[0] is None or (entry_files is not None and entry_files != files):
        return None
    data_version = db.execute("PRAGMA data_version").fetchone()[0]
    witness = _active_witness_token(store, db)
    disk_sig = (files, witness)
    speaker_fence_sig = _active_speaker_fence_sig(store, db)
    caps = getattr(service.wb, "capabilities", None) or {}
    key = (
        db_path,
        data_version,
        entry_wv,
        disk_sig,
        speaker_fence_sig,
        bool(caps.get("minutes_v2")),
        caps.get("model_request_limit"),
        p["project_id"],
        p["id"],
        p.get("role"),
        v["id"],
        v["epoch"],
        bool(v.get("shared")),
        tuple(sorted((v.get("knowledge_modes") or {}).items())),
        tuple(v.get("outputs") or ()),
    )
    return cache, key, db_path, entry_wv, disk_sig


def _active_cache_still_valid(store, db, db_path, write_version, disk_sig):
    info = store.tx_cache_context(db)
    if info is None or store.sync_external_version() != write_version:
        return False
    clean, entry_wv, _ = info
    if not clean or entry_wv != write_version or store.write_version != write_version:
        return False
    return (
        database_files_signature(db_path),
        _active_witness_token(store, db),
    ) == disk_sig


class Knowledge:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def active(
        self, db, p, v, existing=None, *, _existing_from_db=False, _readonly=False
    ):
        from live.obsidian_relations import accessible
        from live.store import LiveError

        if v["paused"] or not v["enabled"] or "knowledge" not in v["outputs"]:
            return []
        probe = None
        if (existing is None or _existing_from_db) and _is_cacheable_projection(
            self.service
        ):
            probe = _active_cache_probe(self.service, db, p, v)
            if probe is not None:
                cache, key, _, _, _ = probe
                hit = cache.get(key)
                if hit is not None:
                    return list(hit) if _readonly else _clone_active(hit)
        out = []
        snapshots = {}
        for r in existing if existing is not None else scoped(db, KNOW, p, v["id"]):
            if (
                r.get("state") != "accepted"
                or v.get("knowledge_modes", {}).get(r["type"], "confirm") == "off"
            ):
                continue
            mid = r["meeting_id"]
            try:
                meeting = accessible(self.service, db, p, mid, v)
                if mid not in snapshots:
                    proj = self.service._project_minutes(p, mid, v)
                    snapshots[mid] = derive(proj) if proj.get("complete") else {}
                f = snapshots[mid].get(r["fact_id"])
                if not f or f["source_hash"] != r["source_hash"] or not f["eligible"]:
                    continue
            except LiveError:
                continue
            out.append((r, f, meeting["title"]))
        if probe is not None:
            cache, key, db_path, write_version, disk_sig = probe
            if _active_cache_still_valid(
                self.store, db, db_path, write_version, disk_sig
            ):
                size_estimate = sum(
                    len(r.get("body", "")) + len(f.get("body", "")) + len(title) + 512
                    for r, f, title in out
                ) + 64
                cache.put(key, out, size_estimate)
        return out

    def groups(self, vid, active):
        groups = {}
        members = {}
        references = {}
        for r, f, title in active:
            gid = group_id(vid, f, r["scope"])
            mid = r["meeting_id"]
            g = groups.setdefault(
                gid,
                {
                    "id": gid,
                    "title": r["topic"],
                    "type": r["type"],
                    "scope": r["scope"],
                    "body": r["body"],
                    "sources": [],
                },
            )
            if (gid, mid) not in members:
                members[gid, mid] = {
                    "meeting_id": mid,
                    "title": title,
                    "id": r["id"],
                    "count": 0,
                }
                g["sources"].append(members[gid, mid])
            unique = references.setdefault((gid, mid), set())
            unique.update((s["segment_id"], s["revision"]) for s in f["source_refs"])
            members[gid, mid]["count"] = len(unique)
        return list(groups.values())

    def compare(self, p, v, mid, item, existing, active, *, _index=None):
        def display(x):
            if isinstance(x, (tuple, list)):
                return "\n".join(display(e) for e in x)
            if x is None:
                return ""
            return (
                x
                if isinstance(x, str)
                else json.dumps(x, ensure_ascii=False, sort_keys=True)
            )

        if _index is not None:
            matching = _index["by_exact"].get((mid, item["id"], item["source_hash"]))
        else:
            matching = next(
                (
                    r
                    for r in existing
                    if r["meeting_id"] == mid
                    and r["fact_id"] == item["id"]
                    and r["source_hash"] == item["source_hash"]
                ),
                None,
            )
        actual_scope = (matching or {}).get("scope", item["scope"])
        item_title_canon = canonical(item["title"])
        actual_scope_canon = canonical(actual_scope)
        item_sem = None
        previous = []
        if _index is not None:
            active_candidates = _index["active_by_type_topic"].get(
                (item["type"], item_title_canon), ()
            )
        else:
            active_candidates = (
                entry
                for entry in active
                if entry[0]["type"] == item["type"]
                and canonical(entry[0]["topic"]) == item_title_canon
            )
        for r, f, title in active_candidates:
            if matching and r["id"] == matching["id"]:
                continue
            same_scope = canonical(r["scope"]) == actual_scope_canon
            if not same_scope:
                rel = "different_scope"
            else:
                if item_sem is None:
                    item_sem = semantics(item)
                rel = "same" if semantics(f) == item_sem else "conflict"
            changes = []
            for key in (
                "scope",
                "body",
                "reason",
                "steps",
                "condition",
                "exclusion",
                "limitation",
            ):
                before = r["scope"] if key == "scope" else f.get(key)
                after = actual_scope if key == "scope" else item.get(key)
                if canonical(before) != canonical(after):
                    changes.append(
                        {"field": key, "old": display(before), "new": display(after)}
                    )
            previous.append(
                {
                    "differences": changes,
                    "id": r["id"],
                    "meeting_id": r["meeting_id"],
                    "source_title": title,
                    "title": r["topic"],
                    "scope": r["scope"],
                    "body": r["body"],
                    "relation": rel,
                }
            )
        # A revised stable fact can invalidate its old source snapshot. It is no
        # longer available as evidence; do not re-display removed material.
        # Its existence still prevents automatic replacement or double publishing.
        if not matching:
            if _index is not None:
                active_ids = _index["active_ids"]
                prior_candidates = _index["accepted_by_mf"].get((mid, item["id"]), ())
            else:
                active_ids = {r["id"] for r, _, _ in active}
                prior_candidates = (
                    prior
                    for prior in existing
                    if prior["meeting_id"] == mid
                    and prior["fact_id"] == item["id"]
                    and prior.get("state") == "accepted"
                )
            for prior in prior_candidates:
                if prior["id"] in active_ids:
                    continue
                if item_sem is None:
                    item_sem = semantics(item)
                same = prior.get("meaning") == item_sem
                previous.append(
                    {
                        "id": prior["id"],
                        "meeting_id": mid,
                        "source_title": "本场先前核对记录",
                        "title": "旧证据已变化",
                        "scope": "旧版未重新核实",
                        "body": "不展示失效原文",
                        "relation": "different_scope"
                        if canonical(prior["scope"]) != actual_scope_canon
                        else "same"
                        if same
                        else "conflict",
                        "differences": [],
                        "source_changed": True,
                    }
                )
        previous.sort(key=lambda r: r["id"])
        conflict = any(r["relation"] != "same" for r in previous)
        return {
            **item,
            "scope": actual_scope,
            "state": matching["state"]
            if matching
            else ("conflict" if conflict else "proposed"),
            "previous": previous,
            "decision_token": opaque(
                v["id"],
                v["epoch"],
                mid,
                item["source_hash"],
                (matching or {}).get("state"),
                previous,
            ),
            "mode": v.get("knowledge_modes", {}).get(item["type"], "confirm"),
        }

    def list(self, p, mid, vid):
        from live.obsidian_relations import accessible

        with self.store.read_transaction(fenced=True) as db:
            v = self.service.grant(db, p, vid)
            accessible(self.service, db, p, mid, v)
            require(not v["paused"], "连接已暂停", 409)
            current = self.service._project_minutes(p, mid, v)
            existing = scoped(db, KNOW, p, vid)
            active = self.active(
                db, p, v, existing, _existing_from_db=True, _readonly=True
            )
            derived = derive(current)
            compare_index = _build_compare_index(existing, active) if derived else None
            return {
                "items": [
                    self.compare(p, v, mid, i, existing, active, _index=compare_index)
                    for i in derived.values()
                ],
                "revision": current.get("revision"),
                "groups": self.groups(vid, active),
            }

    def projection(self, p, mid, vid, rid, group):
        with self.store.read_transaction(fenced=True) as db:
            _, v = self.service._scope(db, p, mid, vid, "knowledge", False)
            return self._projection(db, p, mid, v, rid, group)

    def _projection(self, db, p, mid, v, rid, group):
        from live.minutes_restore import check_current

        check_current(self.store, db)
        if v["paused"] or not v["enabled"] or "knowledge" not in v["outputs"]:
            raise LiveError("该会议证据、范围或授权已变化，知识未发布", 409)
        existing = scoped(db, KNOW, p, v["id"])
        target = next(
            (
                r
                for r in existing
                if r["id"] == rid
                and r["meeting_id"] == mid
                and r.get("state") == "accepted"
            ),
            None,
        )
        require(target is not None, "该会议证据、范围或授权已变化，知识未发布", 409)
        target_type = target.get("type")
        target_topic_canon = canonical(target.get("topic"))
        target_scope_canon = canonical(target.get("scope"))
        narrowed = [
            r
            for r in existing
            if r["id"] == rid
            or (
                r.get("state") == "accepted"
                and r.get("type") == target_type
                and canonical(r.get("topic")) == target_topic_canon
                and canonical(r.get("scope")) == target_scope_canon
            )
        ]
        srcs = [
            (r, f, t)
            for r, f, t in self.active(db, p, v, narrowed, _readonly=True)
            if group_id(v["id"], f, r["scope"]) == group
        ]
        active = next(
            ((r, f) for r, f, _ in srcs if r["id"] == rid and r["meeting_id"] == mid),
            None,
        )
        require(active, "该会议证据、范围或授权已变化，知识未发布", 409)
        srcs.sort(key=lambda a: a[0]["id"])
        r, base = active
        refs = []
        urls = {}
        mids = []
        distinct = set()
        for row, f, title in srcs:
            src_mid = row["meeting_id"]
            if src_mid not in mids:
                mids.append(src_mid)
            for ref in f["source_refs"]:
                key = (src_mid, ref["segment_id"], ref["revision"])
                if key not in distinct:
                    distinct.add(key)
                    refs.append({**ref, "source_mid": src_mid, "source_title": title})
            for link in f["external_sources"]:
                urls[(link["url"], link["accessed_at"])] = dict(link)
        signature = opaque(
            group, [(row["id"], f["source_hash"], row["scope"]) for row, f, _ in srcs]
        )
        return {
            **_clone_json(base),
            "scope": r["scope"],
            "source_refs": refs,
            "external_sources": list(urls.values()),
            "source_hash": signature,
            "source_mids": mids,
        }

    def assert_live(self, db, p, mid, v, note):
        k = self._projection(db, p, mid, v, note["decision_id"], note["group_id"])
        require(
            k["source_hash"] == note["knowledge"]["source_hash"],
            "知识来源刚发生变化，未写出",
            409,
        )

    def decide(self, p, mid, vid, kid, value, *, automatic=False):
        allowed = {
            "action",
            "expected_revision",
            "decision_token",
            "scope",
            "target_ids",
        }
        require(
            set(value) <= allowed
            and set(value) >= {"action", "expected_revision"}
            and type(value["expected_revision"]) is int
            and value["action"]
            in ("accept", "reject", "keep", "replace", "restrict", "parallel"),
            "知识决策无效",
            400,
        )
        action = value["action"]
        requested = value.get("target_ids", [])
        require(
            isinstance(requested, list)
            and len(requested) <= 100
            and all(isinstance(x, str) for x in requested)
            and len(set(requested)) == len(requested),
            "请选择旧口径",
            400,
        )
        with self.store.transaction() as db:
            _, v = self.service._scope(db, p, mid, vid, "knowledge", automatic)
            current = self.service._project_minutes(p, mid, v)
            require(
                current.get("complete")
                and current["revision"] == value["expected_revision"],
                "会议事实已变化，请重读",
                409,
            )
            f = derive(current).get(kid)
            require(f, "候选不存在", 404)
            existing = scoped(db, KNOW, p, vid)
            f_type = f["type"]
            f_topic_canon = canonical(f["title"])
            narrowed = [
                r
                for r in existing
                if r.get("state") == "accepted"
                and (
                    (
                        r.get("type") == f_type
                        and canonical(r.get("topic")) == f_topic_canon
                    )
                    or (r.get("meeting_id") == mid and r.get("fact_id") == kid)
                )
            ]
            old = self.active(db, p, v, narrowed, _readonly=True)
            item = self.compare(p, v, mid, f, existing, old)
            require(item["mode"] != "off", "这类知识已关闭", 403)
            rid = opaque(vid, mid, kid, f["source_hash"])
            previous = next((r for r in existing if r["id"] == rid), None)
            retry = bool(
                previous
                and previous.get("decision") == action
                and set(previous.get("target_ids", [])) == set(requested)
                and (
                    action != "restrict" or previous.get("scope") == value.get("scope")
                )
                and (
                    not value.get("decision_token")
                    or value["decision_token"]
                    in (previous.get("review_token"), item["decision_token"])
                )
            )
            if not retry:
                require(
                    not previous
                    or value.get("decision_token") == item["decision_token"],
                    "请重新读取当前决定和差异",
                    409,
                )
                conflicts = {
                    c["id"] for c in item["previous"] if c["relation"] != "same"
                }
                require(
                    not value.get("decision_token")
                    or value["decision_token"] == item["decision_token"],
                    "核对后旧口径已变化，请重新比较",
                    409,
                )
                if conflicts and action != "reject":
                    require(
                        value.get("decision_token") == item["decision_token"]
                        and set(requested) == conflicts
                        and action in ("keep", "replace", "restrict", "parallel"),
                        "逐项确认现有口径及差异，不得直接替代",
                        409,
                    )
                else:
                    require(
                        not requested and action not in ("keep", "replace"),
                        "未确认当前比较对象",
                        409,
                    )
                if automatic:
                    require(
                        item["mode"] == "auto"
                        and not item["previous"]
                        and item["state"] == "proposed"
                        and action == "accept",
                        "此建议需要人工确认",
                        409,
                    )
                if action not in ("reject", "keep"):
                    require(f["eligible"], "证据或范围不完整，不能发布", 409)
                if action == "replace":
                    require(
                        all(
                            r["relation"] == "conflict"
                            for r in item["previous"]
                            if r["id"] in requested
                        ),
                        "不同适用范围应并存，不能取代",
                        409,
                    )
                scope = f["scope"]
                if action == "restrict":
                    chosen = value.get("scope")
                    require(
                        isinstance(chosen, str)
                        and 0 < len(chosen.strip()) <= 160
                        and not any(ord(x) < 32 for x in chosen)
                        and canonical(chosen) != canonical(f["scope"])
                        and all(
                            canonical(chosen) != canonical(r["scope"])
                            for r in item["previous"]
                            if r["relation"] == "conflict"
                        ),
                        "请给出不同的具体适用范围",
                        400,
                    )
                    scope = chosen.strip()
                elif "scope" in value:
                    raise LiveError("仅限定范围时可修改范围", 400)
                if action == "replace":
                    for oldrow in existing:
                        if oldrow["id"] in requested:
                            oldrow.update(state="superseded", superseded_by=rid)
                            self.store._put(db, KNOW, oldrow["id"], oldrow)
                if previous and previous.get("state") == "superseded":
                    raise LiveError("旧条目已被替代，不得自动复活", 409)
                state = (
                    "kept"
                    if action == "keep"
                    else "rejected"
                    if action == "reject"
                    else "accepted"
                )
                rec = {
                    **tags(p),
                    "id": rid,
                    "vault_id": vid,
                    "meeting_id": mid,
                    "source_hash": f["source_hash"],
                    "meaning": semantics(f),
                    "type": f["type"],
                    "fact_id": kid,
                    "scope": scope,
                    "topic": f["title"],
                    "body": f["body"],
                    "decision": action,
                    "state": state,
                    "decided_at": time.time(),
                    "review_token": item["decision_token"],
                    "target_ids": sorted(requested),
                }
                self.store._put(db, KNOW, rid, rec)
            else:
                rec = previous
        if rec["state"] != "accepted":
            return {"id": kid, "state": rec["state"]}
        group = group_id(vid, f, rec["scope"])
        k = self.projection(p, mid, vid, rid, group)
        prepared = {
            **current,
            "title": k["title"],
            "knowledge": k,
            "decision_id": rid,
            "group_id": group,
        }
        output = self.service._export_one(
            p, mid, vid, "knowledge", prepared, kid, "publish", automatic
        )
        output.pop("_seal", None)
        return {
            "state": "accepted",
            "group_id": group,
            "source_count": len(k["source_mids"]),
            "artifact": output,
        }
