"""Owner-scoped, opt-in vault grants and immutable local artifacts. No cloud client."""

import collections
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
import unicodedata
import weakref

from live.obsidian_files import (
    VaultFS,
    canonical_dir_path,
    components,
    exclusive_move,
    fingerprint,
    frontmatter_all_scalars,
    frontmatter_all_vera_ids,
    frontmatter_vera_id,
    paths_overlap,
    safe_label,
)
from live.obsidian_render import (
    LABELS,
    REQUIRED,
    TEMPLATES,
    OUTPUT_NAMES,
    opaque,
    options,
    render,
    taskid,
    text as rendered_text,
)
from live.obsidian_suppression import normalized
from live.store import (
    JSON_IDENTIFIER_CANDIDATE,
    LiveError,
    WB_OBS_ART_KNOW_SOURCES_WHERE,
    WB_OBS_ART_SERIES_WHERE,
    WB_OBS_REL_SOURCE_MID_WHERE,
    database_files_signature,
    require,
    safe_json_instr_needle,
)


GRANT = "wb_obsidian_grant"
ART = "wb_obsidian_artifact"
REL = "wb_obsidian_binding"
KNOW = "wb_obsidian_knowledge"
EXCLUDE = "wb_obsidian_exclusion"
PREVIEW = "wb_obsidian_preview"
USE = ("ask", "understand", "verify", "organize")
OUTPUTS = (
    "minutes",
    "personal",
    "verification",
    "note",
    "knowledge",
    "transcript",
    "audio",
)
AUTO_OUTPUTS = ("minutes", "personal", "verification", "transcript", "note", "audio")
READING_VERSION = 1


def scoped(db, kind, principal, vault=None, *, meeting_id=None):
    query = "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
    args = [kind, principal["project_id"], principal["id"]]
    if vault is not None:
        query += " AND json_extract(data,'$.vault_id')=?"
        args.append(vault)
    if meeting_id is not None:
        query += " AND json_extract(data, '$.meeting_id')=?"
        args.append(meeting_id)
    return [json.loads(row[0]) for row in db.execute(query, args)]


def tags(principal):
    return {"project_id": principal["project_id"], "owner": principal["id"]}


def subset(values, allowed):
    require(
        isinstance(values, list)
        and len(values) <= len(allowed)
        and all(isinstance(v, str) and v in allowed for v in values)
        and len(set(values)) == len(values),
        "配置的类别或用途无效",
        400,
    )
    return list(values)


def directory_list(values):
    require(isinstance(values, list) and len(values) <= 24, "请选择有效的目录列表", 400)
    for value in values:
        components(value)
    return list(dict.fromkeys(values))


def public(vault):
    keys = (
        "id",
        "name",
        "epoch",
        "enabled",
        "auto",
        "outputs",
        "template",
        "folder",
        "quotes",
        "shared",
        "read_folders",
        "match_folders",
        "purposes",
        "template_sections",
        "folders",
        "paused",
        "knowledge_modes",
        "verified_vault_id",
    )
    return {
        **{k: vault[k] for k in keys if k in vault},
        "template_layout": vault.get("template_layout", {}),
        "saved_templates": [
            {"id": key, "name": t["name"]}
            for key, t in vault.get("template_library", {}).items()
        ],
    }


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _task_body_lines(content):
    """Keep Markdown indentation and the full opening fence when proving task ownership."""
    header = False
    fence = comment = ""
    for index, raw in enumerate(content.decode("utf-8-sig", errors="replace").splitlines()):
        line = raw.rstrip()
        if index == 0 and line == "---":
            header = True
            continue
        if header:
            header = line not in ("---", "...")
            continue
        if not line:
            continue
        trimmed = line.lstrip()
        if line.startswith(("    ", "\t")):
            if not comment and not fence:
                yield line, False
            continue
        if fence:
            if trimmed.startswith(fence) and not trimmed.strip(fence[0]):
                fence = ""
            continue
        if not comment and trimmed.startswith(("~~~", "```")):
            fence = trimmed[: len(trimmed) - len(trimmed.lstrip(trimmed[0]))]
            continue
        if comment or "%%" in line or "<!--" in line:
            if not comment:
                yield line, False
            for token in re.finditer(r"<!--|-->|%%", line):
                if token[0] == comment:
                    comment = ""
                elif not comment and token[0] != "-->":
                    comment = "-->" if token[0] == "<!--" else "%%"
            continue
        yield line, True


def _task_blocks(content, known, checked_ids, unkeyed):
    by_block = {}
    for line, can_own in _task_body_lines(content):
        body, sep, block = line.rpartition(" ^")
        label = body if sep else line
        checkbox = re.match(r"(?:[-+*]|\d{1,9}[.)])[ \t]+\[.\][ \t]+(.+)", label.lstrip(" >\t"))
        if checkbox:
            # Users can turn a generated link into a task. A reference, a nested
            # item or an inline comment can veto migration, never prove ownership.
            linked = {
                tid for tid in re.findall(r"#\^(t-[a-f0-9]{16})(?=\||\]\])", checkbox[1])
                if tid in known
            }
            checked_ids.update(linked)
            if sep and block in known:
                checked_ids.add(block)
            elif not linked:
                caption = normalized(checkbox[1])
                unkeyed.add(caption)
                unkeyed.add(caption.partition(" ✅")[0])
        if can_own and sep and block in known:
            by_block[block] = (line, bool(checkbox)) if block not in by_block else (None, False)
    return by_block


def _published_task_blocks(receipt, content, wanted, by_block):
    # Old receipts hash both the original line (including ^tid) and a stripped
    # copy without the block ID. Only the former can prove a plain publication.
    hashes = set(receipt.get("line_hashes") or ())
    digest = fingerprint(content)
    for tid in wanted:
        target = receipt["anchors"][tid]
        line, checkbox = by_block.get(tid, (None, False))
        usable = bool(line) and target.get("path") == receipt["path"] and target.get("block") == tid
        plain = False
        if usable and not checkbox:
            plain = (
                line.startswith("- ")
                and not line.startswith("- [")
                and (digest == receipt["hash"] or fingerprint(normalized(line).encode()) in hashes)
            )
        # A proven plain reservation may be transferred to a new checkbox.
        # It is never itself a valid link for an inherited or pending task.
        proof = (digest, normalized(line[2:].rpartition(" ^")[0])) if plain else None
        yield tid, {**target, "missing": not (usable and checkbox)}, proof


def _artifact_witness_token(store, db):
    fence = getattr(store, "_minutes_restore_fence", None)
    return fence.token(db) if fence is not None else None


def vault_cache_signature(store, db):
    """Only a clean, fenced snapshot of the current database may use either vault cache."""
    from live.minutes_restore import check_current

    check_current(store, db)
    tx_ctx = getattr(store, "tx_cache_context", None)
    info = tx_ctx(db) if tx_ctx else None
    if info is None:
        return None
    clean, entry_wv, entry_files = info
    if not clean or store.sync_external_version() != entry_wv or store.write_version != entry_wv:
        return None
    path = store._resolved_path
    files = database_files_signature(path)
    if files[0] is None or getattr(db, "file_identity", None) != files[0][:2]:
        return None
    if entry_files is not None and entry_files != files:
        return None
    data_version = db.execute("PRAGMA data_version").fetchone()[0]
    return path, entry_wv, data_version, files, _artifact_witness_token(store, db)


def load_artifact_suppression(service, db, principal, v):
    """Fetch immutable (all_paths, written_paths, known_lines, Denials), using VaultService cache when available."""
    snap_fn = getattr(service, "artifact_suppression_snapshot", None)
    if snap_fn is not None:
        return snap_fn(db, principal, v)
    return _read_artifact_suppression(db, principal, v)


def _read_artifact_suppression(db, principal, v):
    from live.obsidian_suppression import load as load_denials

    records = scoped(db, ART, principal, v["id"])
    denied = load_denials(db, principal, v, records)
    all_paths = frozenset(r["path"] for r in records)
    written_paths = frozenset(r["path"] for r in records if r["state"] == "written")
    known_lines = frozenset(h for r in records for h in r.get("line_hashes", ()))
    return all_paths, written_paths, known_lines, denied


class _ArtifactSuppressionCache:
    """Bounded, thread-safe LRU cache for immutable (all_paths, written_paths, known_lines, Denials)."""

    def __init__(self, *, maxsize=32, max_bytes=96 * 1024 * 1024):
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

    def put(self, key, snapshot, size_estimate):
        if size_estimate > self._max_bytes:
            return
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


class _VeraIdFolderIndex:
    """Per-root incremental stamp cache of frontmatter vera_id values."""

    __slots__ = ("lock", "stamps", "dev_ino", "ids_by_path", "paths_by_id")

    def __init__(self):
        self.lock = threading.Lock()
        self.stamps = {}
        self.dev_ino = {}
        self.ids_by_path = {}
        self.paths_by_id = {}

    def _remove(self, path):
        self.stamps.pop(path, None)
        self.dev_ino.pop(path, None)
        old_ids = self.ids_by_path.pop(path, None)
        if old_ids:
            for vid in old_ids:
                bucket = self.paths_by_id.get(vid)
                if bucket is not None:
                    bucket.discard(path)
                    if not bucket:
                        self.paths_by_id.pop(vid, None)

    def _put(self, path, stamp, dev_ino, ids):
        self._remove(path)
        self.stamps[path] = stamp
        self.dev_ino[path] = dev_ino
        if ids:
            self.ids_by_path[path] = ids
            for vid in ids:
                bucket = self.paths_by_id.get(vid)
                if bucket is None:
                    self.paths_by_id[vid] = {path}
                else:
                    bucket.add(path)


class _VeraIdHeaderCache:
    """Bounded LRU cache reusing VaultFS.scan_entity_headers incremental stat verification."""

    _APFS_RACY_NS = 10_000_000       # 10 ms on high-res birthtime FS (e.g. macOS APFS)
    _COARSE_RACY_NS = 2_000_000_000  # 2 s on coarse-tick FS (Linux jiffy / FAT / exFAT / NFS / SMB)

    def __init__(self, *, maxsize=16, clock_ns=time.time_ns):
        self.lock = threading.Lock()
        self.items = collections.OrderedDict()
        self.maxsize = maxsize
        self._clock_ns = clock_ns

    @classmethod
    def _is_racy_stamp(cls, stamp, scan_start_ns, scan_end_ns):
        if stamp is None:
            return True
        mtime_ns, ctime_ns, born = stamp[3], stamp[4], stamp[5]
        if mtime_ns == 0:
            return True
        latest_ns = mtime_ns if mtime_ns >= ctime_ns else ctime_ns
        if born is not None and (mtime_ns % 1_000_000) != 0 and (ctime_ns % 1_000_000) != 0:
            tick_ns = cls._APFS_RACY_NS
        else:
            tick_ns = cls._COARSE_RACY_NS
        return (scan_start_ns - tick_ns) <= latest_ns <= (scan_end_ns + tick_ns)

    def drop(self, vault_id):
        with self.lock:
            for key in [k for k in self.items if k[0] == vault_id]:
                self.items.pop(key, None)

    def clear(self):
        with self.lock:
            self.items.clear()

    def has_duplicate(self, fs, vault_id, existing_roots, receipt_path, identity, target_id):
        if not existing_roots:
            return False
        key = (vault_id, str(fs.root), tuple(fs.identity), tuple(existing_roots))
        with self.lock:
            entry = self.items.get(key)
            if entry is None:
                entry = _VeraIdFolderIndex()
                self.items[key] = entry
                while len(self.items) > self.maxsize:
                    self.items.popitem(last=False)
            else:
                self.items.move_to_end(key)
        with entry.lock:
            scan_start_ns = self._clock_ns()
            try:
                seen_valid, updated, _dirs, _root_dev_ino, _all = fs.scan_entity_headers(
                    existing_roots, entry.stamps if entry.stamps else None
                )
            except (OSError, LiveError):
                entry.stamps.clear()
                entry.dev_ino.clear()
                entry.ids_by_path.clear()
                entry.paths_by_id.clear()
                with self.lock:
                    if self.items.get(key) is entry:
                        self.items.pop(key, None)
                raise
            scan_end_ns = self._clock_ns()
            gone = entry.stamps.keys() - seen_valid
            for path in gone:
                entry._remove(path)
            unstable_dup = False
            for path, stamp, raw, seal in updated:
                ids = frozenset(frontmatter_all_vera_ids(raw))
                dev_ino = list(seal[:2])
                if stamp is None or self._is_racy_stamp(stamp, scan_start_ns, scan_end_ns):
                    entry._remove(path)
                    if path != receipt_path and dev_ino != identity and target_id in ids:
                        unstable_dup = True
                else:
                    entry._put(path, stamp, dev_ino, ids)
            if unstable_dup:
                return True
            matches = entry.paths_by_id.get(target_id)
            if not matches:
                return False
            for other_path in matches:
                if other_path == receipt_path:
                    continue
                if entry.dev_ino.get(other_path) == identity:
                    continue
                return True
            return False


class VaultService:
    def __init__(self, wb, project_minutes):
        self.wb, self.store, self.minutes = wb, wb.store, project_minutes
        from live.obsidian_index import IndexPool
        from live.obsidian_knowledge import _KnowledgeActiveCache
        from live.obsidian_query import EntityIndexPool
        from live.obsidian_share import Shares

        self.shares = Shares(self)
        from live.obsidian_audio import AudioOutput

        self.audio = AudioOutput(self)
        self.indexes = IndexPool()
        self.entity_indexes = EntityIndexPool()
        self._vera_id_cache = _VeraIdHeaderCache()
        self._knowledge_active_cache = _KnowledgeActiveCache()
        self._artifact_suppression_cache = _ArtifactSuppressionCache()
        cache_ref = weakref.ref(self._knowledge_active_cache)
        art_cache_ref = weakref.ref(self._artifact_suppression_cache)

        def _clear_vault_caches(_external):
            cache = cache_ref()
            if cache is not None:
                cache.clear()
            art_cache = art_cache_ref()
            if art_cache is not None:
                art_cache.clear()

        self.store.add_invalidation_listener(_clear_vault_caches)
        from live.obsidian_monitor import IndexMonitor

        self.index_monitor = IndexMonitor(self)

    def close(self):
        self.shares.close()
        self.index_monitor.close()
        self.indexes.close()
        self.entity_indexes.close()
        self._vera_id_cache.clear()
        self._knowledge_active_cache.clear()
        self._artifact_suppression_cache.clear()

    def artifact_suppression_snapshot(self, db, principal, v):
        """Return immutable (all_paths, written_paths, known_lines, Denials) under fenced cache."""
        signature = vault_cache_signature(self.store, db)
        cache = self._artifact_suppression_cache
        if signature is not None:
            key = (
                signature,
                v["id"],
                v["epoch"],
                principal["id"],
                principal["project_id"],
                v.get("owner"),
                v.get("project_id"),
                v.get("suppression_salt") or "",
            )
            hit = cache.get(key)
            if hit is not None:
                return hit
        snapshot = _read_artifact_suppression(db, principal, v)
        if signature is not None and vault_cache_signature(self.store, db) == signature:
            all_paths, written_paths, known_lines, denied = snapshot
            size_estimate = (
                len(all_paths)
                + len(written_paths)
                + len(known_lines)
                + len(denied.tokens)
                + sum(len(s) for s in denied.curr.values())
            ) * 96 + 512
            cache.put(key, snapshot, size_estimate)
        return snapshot

    def owner(self, db, principal):
        from live.minutes_restore import check_current

        check_current(self.store, db)
        return self.store._acl(db, principal, principal["project_id"], {"owner"})

    def grant(self, db, principal, vid):
        self.owner(db, principal)
        v = self.store._get(db, GRANT, vid)
        require(
            v["owner"] == principal["id"]
            and v["project_id"] == principal["project_id"],
            "库不存在",
            404,
        )
        return v

    def list(self, principal):
        with self.store.read_transaction(fenced=True) as db:
            self.owner(db, principal)
            return {
                "vaults": [public(v) for v in scoped(db, GRANT, principal)],
                "templates": options(),
            }

    def select(self, principal, root, *, reconnect=None):
        result = self._select(principal, root, reconnect)
        if reconnect is not None:
            self.indexes.drop(result["id"])
            self.entity_indexes.drop(result["id"])
            self._vera_id_cache.drop(result["id"])
            self._knowledge_active_cache.clear()
            self._artifact_suppression_cache.clear()
            self.shares.forget(result["id"])
            self.index_monitor.refresh_registrations()
        return result

    def _select(self, principal, root, reconnect):
        require(
            isinstance(root, str) and len(root) <= 4096 and "\x00" not in root,
            "库位置无效",
            400,
        )
        p = Path(root)
        require(
            p.is_absolute()
            and p != Path.home()
            and not any(s.startswith(".") for s in p.parts)
            and p != Path("/")
            and len(p.parts) >= 3,
            "请选择独立库，不得选系统或隐藏目录",
            400,
        )
        with self.store.transaction() as db:
            self.owner(db, principal)
            storage = self.store._get(db, "wb_storage", "default")
            excluded = [
                self.store.path.parent,
                storage["default_output_root"],
                storage["output_root"],
            ]
            excluded.extend(
                m["output_root"]
                for m in self.store._all(db, "wb_meeting")
                if m.get("output_root")
            )
            for e in excluded:
                require(
                    not paths_overlap(p, e),
                    "库不能与 Vera 状态或会议归档重叠",
                    400,
                )
            identity = VaultFS.identify(p)
            p = canonical_dir_path(p)
            grants = scoped(db, GRANT, principal)
            folded_p = unicodedata.normalize("NFC", str(p)).casefold()
            matches = [
                v
                for v in grants
                if v["root"] == str(p)
                or (
                    v["identity"][:2] == identity[:2]
                    and unicodedata.normalize("NFC", v["root"]).casefold() == folded_p
                )
            ]
            if not matches and len(identity) > 2:
                remounted = []
                for v in grants:
                    old = v["identity"]
                    if len(old) > 2 and old[1:] == identity[1:] and old[0] != identity[0]:
                        try:
                            still_there = VaultFS.identify(v["root"]) == old
                        except (OSError, LiveError):
                            still_there = False
                        if not still_there:
                            remounted.append(v)
                if len(remounted) == 1:
                    matches = remounted
            require(len(matches) <= 1, "此位置已有多条库授权，请先核对并断开重复项", 409)
            if not matches:
                require(
                    not any(v["identity"][:2] == identity[:2] for v in grants),
                    "此目录已存在库授权，请先核对并断开原授权",
                    409,
                )
            if matches:
                v = matches[0]
                old = v["identity"]
                require(
                    old[1] == identity[1] and (len(old) == 2 or old[2:] == identity[2:]),
                    "所选目录或磁盘与原库不符，请核对位置。原库授权已保留。",
                    409,
                )
                if old[0] == identity[0]:
                    require(reconnect is None, "重连确认已失效，请重新选择", 409)
                    if old != identity or v["root"] != str(p):
                        v["identity"] = identity
                        v["root"] = str(p)
                        self.store._put(db, GRANT, v["id"], v)
                    return public(v)
                # Bind native confirmation to both the selected directory and the
                # exact permissions it would restore. Do not read notes before it.
                token = (
                    opaque("reconnect", v["id"], v["epoch"], old, identity)
                    if v["root"] == str(p)
                    else opaque("reconnect", v["id"], v["epoch"], old, identity, str(p))
                )
                if reconnect is None:
                    return {"reconnect": token}
                require(reconnect == token, "重连确认已失效，请重新选择", 409)
                self._reconnect(db, principal, v, identity, new_root=str(p))
                return public(v)
            require(reconnect is None, "原库授权已断开，请重新选择", 409)
            v = {
                **tags(principal),
                "id": secrets.token_hex(16),
                "writer": secrets.token_hex(12),
                "root": str(p),
                "identity": identity,
                "name": p.name,
                "epoch": 1,
                "enabled": False,
                "auto": False,
                "paused": False,
                "shared": False,
                "outputs": [],
                "folder": "Vera",
                "folders": {},
                "template": "project",
                "template_sections": [],
                "quotes": False,
                "read_folders": [],
                "match_folders": [],
                "purposes": [],
                "auto_since": None,
                "knowledge_modes": {
                    k: "confirm"
                    for k in ("verification", "definition", "principle", "method")
                },
            }
            self.store._put(db, GRANT, v["id"], v)
            return public(v)

    def _reconnect(self, db, principal, v, identity, *, new_root=None):
        old = v["identity"]
        target_root = new_root or v["root"]
        fs = VaultFS(target_root, identity)
        # Verify exported Markdown pages on remount even when volume UUID matches,
        # so tampered or replaced notes never silently inherit prior file_id trust.
        prior_md = 0
        verified_md = 0
        tampered = False
        for record in scoped(db, ART, principal, v["id"]):
            key = record.get("file_id")
            if record["state"] != "written" or not key or key[0] != old[0]:
                continue
            if record["kind"] == "audio":
                try:
                    current = fs.entity_identity(record["path"])[:2]
                except (LiveError, OSError):
                    continue
                if current[1] != key[1]:
                    continue
                record["file_id"] = current
                self.store._put(db, ART, record["id"], record)
                continue
            prior_md += 1
            try:
                data, current = fs.read(record["path"], expected=None)
            except FileNotFoundError:
                continue
            except (LiveError, OSError):
                tampered = True
                continue
            if current[1] != key[1] or not (
                fingerprint(data) == record["hash"]
                or frontmatter_vera_id(data) == record["id"]
            ):
                tampered = True
                continue
            verified_md += 1
            record["file_id"] = current
            self.store._put(db, ART, record["id"], record)
        verified = (not tampered) and (
            verified_md > 0 if (len(old) <= 2 or prior_md > 0) else True
        )
        require(
            verified,
            "旧授权缺少磁盘标识或无法核对原库导出页。请恢复原页后重试，或断开后重新授权。",
            409,
        )
        for binding in scoped(db, REL, principal, v["id"]):
            key = binding.get("identity")
            if not key or key[0] != old[0]:
                continue
            try:
                current = fs.entity_identity(binding["path"])
            except (LiveError, OSError):
                continue
            obj = binding.get("object_key")
            if current[1] != key[1] or (obj and obj[1:] != current[1:]):
                continue
            binding["identity"] = current[:2]
            if obj:
                binding["object_key"] = current
            self.store._put(db, REL, binding["id"], binding)
        require(VaultFS.identify(target_root) == identity, "库位置有变化，请重新选择", 409)
        v["root"] = target_root
        v["identity"] = identity
        v["epoch"] += 1
        self.store._put(db, GRANT, v["id"], v)

    def configure(self, principal, vid, value, *, disconnect=False):
        result = self._configure(principal, vid, value, disconnect=disconnect)
        self.indexes.drop(vid)
        self.entity_indexes.drop(vid)
        self._vera_id_cache.drop(vid)
        self._knowledge_active_cache.clear()
        self._artifact_suppression_cache.clear()
        self.shares.forget(vid)
        self.index_monitor.refresh_registrations()
        return result

    def _configure(self, principal, vid, value, *, disconnect=False):
        allowed = {
            "expected_epoch",
            "enabled",
            "auto",
            "paused",
            "shared",
            "outputs",
            "folder",
            "folders",
            "template",
            "quotes",
            "match_folders",
            "read_folders",
            "purposes",
            "ack_local_visibility",
            "template_sections",
            "knowledge_modes",
            "template_layout",
        }
        require(
            isinstance(value, dict) and not value.keys() - allowed,
            "库配置字段无效",
            400,
        )
        with self.store.transaction() as db:
            v = self.grant(db, principal, vid)
            require(
                type(value.get("expected_epoch")) is int
                and value.get("expected_epoch") == v["epoch"],
                "设置已变，请刷新后重试",
                409,
            )
            if disconnect:
                from live.obsidian_suppression import archive_on_disconnect

                # Preserve legacy vault salt and opaque exported origin hashes
                # so disconnect -> delete_meeting -> reconnect cannot resurrect content.
                archive_on_disconnect(db, v)
                # Keep files on disk and remove the private connection/locators and derived grants.
                # Retain owner-scoped wb_obsidian_suppression tombstones so reconnecting
                # the same vault cannot resurrect deleted meeting content.
                for k in (
                    ART,
                    REL,
                    KNOW,
                    EXCLUDE,
                    PREVIEW,
                    "wb_obsidian_counter",
                ):
                    db.execute(
                        "DELETE FROM records WHERE kind=? AND json_extract(data,'$.vault_id')=?",
                        (k, vid),
                    )
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (GRANT, vid))
                return {
                    "disconnected": True,
                    "message": "已断开，库内现有文件与第三方副本不受影响。",
                }
            old = dict(v)
            for key in ("enabled", "auto", "paused", "shared", "quotes"):
                if key in value:
                    require(type(value[key]) is bool, "开关格式无效", 400)
                    v[key] = value[key]
            if value.get("enabled") is False:
                v["auto"] = False
            if "outputs" in value:
                v["outputs"] = subset(value["outputs"], OUTPUTS)
            if "purposes" in value:
                v["purposes"] = subset(value["purposes"], USE)
            if "folder" in value:
                components(value["folder"])
                v["folder"] = value["folder"]
            if "folders" in value:
                require(
                    isinstance(value["folders"], dict)
                    and not value["folders"].keys() - set(OUTPUTS),
                    "类别目录无效",
                    400,
                )
                for s in value["folders"].values():
                    components(s)
                v["folders"] = dict(value["folders"])
            if "knowledge_modes" in value:
                modes = value["knowledge_modes"]
                require(
                    isinstance(modes, dict)
                    and set(modes)
                    <= {"verification", "method", "definition", "principle"}
                    and all(
                        isinstance(m, str) and m in ("off", "confirm", "auto")
                        for m in modes.values()
                    ),
                    "知识授权无效",
                    400,
                )
                v["knowledge_modes"] = {**v.get("knowledge_modes", {}), **modes}
            if "template" in value:
                require(
                    isinstance(value["template"], str)
                    and value["template"] in TEMPLATES,
                    "模板不存在",
                    400,
                )
                v["template"] = value["template"]
                v["template_sections"] = []
            if "template_layout" in value:
                from live.obsidian_templates import layout

                v["template_layout"] = layout(value["template_layout"])
            if "template_sections" in value:
                order = subset(value["template_sections"], LABELS)
                require(
                    not order or set(REQUIRED).issubset(order), "不能删除必需分区", 400
                )
                v["template_sections"] = order
            fs = VaultFS(v["root"], v["identity"])
            for which in ("match_folders", "read_folders"):
                if which in value:
                    v[which] = directory_list(value[which])
                    for rel in v[which]:
                        with fs.folder(rel):
                            pass
            changed = {k for k in v if old.get(k) != v[k]}
            if not changed:
                return public(v)
            if v["enabled"] and changed & {
                "enabled",
                "auto",
                "outputs",
                "quotes",
                "folder",
                "folders",
                "shared",
                "knowledge_modes",
            }:
                require(
                    value.get("ack_local_visibility") is True,
                    "请先确认目标与库内可见性（第三方可能同步）",
                    400,
                )
            if v["auto"]:
                require(
                    v["enabled"] and bool(v["outputs"]) and not v["shared"],
                    "共享库未验证多设备写入，仅支持手动发布；自动写需启用指定输出。",
                    409,
                )
            if not old["auto"] and v["auto"]:
                v["auto_since"] = time.time()
            if "match_folders" in changed:
                db.execute(
                    "DELETE FROM records WHERE kind=? AND json_extract(data,'$.vault_id')=?",
                    (REL, vid),
                )
            v["epoch"] += 1
            self.store._put(db, GRANT, vid, v)
            return public(v)

    def after_minutes(self, principal, mid):
        with self.store.read_transaction(fenced=True) as db:
            self.owner(db, principal)
            m = self.wb._meeting(db, principal, mid)
            vs = [
                v
                for v in scoped(db, GRANT, principal)
                if v["auto"]
                and v["enabled"]
                and not v["paused"]
                and not v["shared"]
                and v["auto_since"] is not None
                and m["created_at"] >= v["auto_since"]
            ]
        results = []
        for v in vs:
            try:
                kinds = [k for k in AUTO_OUTPUTS if k in v["outputs"]]
                if kinds:
                    results.append(
                        self.export(
                            principal,
                            mid,
                            {"vault_id": v["id"], "mode": "publish", "kinds": kinds},
                            automatic=True,
                        )
                    )
                if (
                    "knowledge" in v["outputs"]
                    and "auto" in v.get("knowledge_modes", {}).values()
                ):
                    from live.obsidian_knowledge import Knowledge

                    engine = Knowledge(self)
                    view = engine.list(principal, mid, v["id"])
                    for it in view["items"]:
                        if (
                            it["mode"] == "auto"
                            and it["eligible"]
                            and it["state"] == "proposed"
                            and not it["previous"]
                        ):
                            results.append(
                                engine.decide(
                                    principal,
                                    mid,
                                    v["id"],
                                    it["id"],
                                    {
                                        "action": "accept",
                                        "expected_revision": view["revision"],
                                        "decision_token": it["decision_token"],
                                    },
                                    automatic=True,
                                )
                            )
            except (LiveError, OSError):
                results.append({"state": "blocked", "vault_id": v["id"]})
        return results

    @staticmethod
    def forget_meeting(db, mid, project_id):
        from live.obsidian_retry import KIND as RETRY
        from live.obsidian_suppression import preserve

        preserve(db, mid, project_id)
        for kind in (ART, KNOW, REL, EXCLUDE, PREVIEW, RETRY):
            db.execute(
                "DELETE FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
                "AND json_extract(data,'$.meeting_id')=?",
                (kind, project_id, mid),
            )
        db.execute(
            f"DELETE FROM records WHERE {WB_OBS_REL_SOURCE_MID_WHERE} "
            "AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.source_mid')=?",
            (project_id, mid),
        )
        # Invalidate composite receipts containing this origin, without writing to the user vault.
        # Surviving per-source decisions are intentionally not rolled back or promoted; the group view rebuilds from them.
        mid_needle = safe_json_instr_needle(mid)
        ks_instr = JSON_IDENTIFIER_CANDIDATE if mid_needle is not None else ""
        ks_params = [project_id, *([mid_needle] if mid_needle is not None else []), mid]
        db.execute(
            f"DELETE FROM records WHERE {WB_OBS_ART_KNOW_SOURCES_WHERE} "
            f"AND json_extract(data,'$.project_id')=?{ks_instr} AND EXISTS "
            "(SELECT 1 FROM json_each(records.data,'$.knowledge_sources') WHERE value=?)",
            ks_params,
        )
        # No reading, changing or deleting the user's vault files here.

    def exclude(self, principal, mid, vid, value):
        with self.store.transaction() as db:
            self.wb._meeting(db, principal, mid)
            v = self.grant(db, principal, vid)
            require(type(value) is bool, "请明确是否排除此场", 400)
            previous = db.execute(
                "SELECT data FROM records WHERE kind=? AND id=?",
                (EXCLUDE, opaque(vid, mid)),
            ).fetchone()
            if bool(previous and json.loads(previous[0]).get("excluded")) != value:
                v["epoch"] += 1
                self.store._put(db, GRANT, vid, v)
            self.store._put(
                db,
                EXCLUDE,
                opaque(vid, mid),
                {
                    **tags(principal),
                    "vault_id": vid,
                    "meeting_id": mid,
                    "excluded": value,
                },
            )
        self.indexes.drop(vid)
        self.entity_indexes.drop(vid)
        self._vera_id_cache.drop(vid)
        self._knowledge_active_cache.clear()
        self._artifact_suppression_cache.clear()
        self.shares.forget(vid)
        self.index_monitor.refresh_registrations()
        return {"excluded": value}

    def _scope(self, db, principal, mid, vid, kind, automatic):
        m = self.wb._meeting(db, principal, mid)
        v = self.grant(db, principal, vid)
        require(
            m["state"] == "ended"
            and v["enabled"]
            and not v["paused"]
            and kind in v["outputs"],
            "未结束、已暂停或尚未授权这类输出",
            403,
        )
        row = db.execute(
            "SELECT data FROM records WHERE kind=? AND id=?",
            (EXCLUDE, opaque(vid, mid)),
        ).fetchone()
        require(not row or not json.loads(row[0])["excluded"], "本场已排除", 403)
        if automatic:
            require(
                v["auto"]
                and not v["shared"]
                and v["auto_since"] is not None
                and m["created_at"] >= v["auto_since"],
                "本场不在自动写入范围内",
                403,
            )
        return m, v

    def _special(self, p, mid, kind, item=None):
        with self.store.read_transaction(fenced=True) as db:
            m = self.wb._meeting(db, p, mid)
            self.owner(db, p)
            if kind == "transcript":
                from live.meeting_archive import final_segments, transcript_fingerprint
                from live.transcript_reading_archive import _coverage_incomplete

                rows = final_segments(self.wb, db, m, include_disputed=True)
                require(bool(rows), "没有可导出的定稿原话", 409)
                return {
                    "complete": True,
                    "title": m["title"],
                    "transcript": rows,
                    "transcript_gaps": bool(_coverage_incomplete(m)),
                    "revision": int(transcript_fingerprint(rows)[:13], 16),
                    "sections": {},
                }
            if kind == "note":
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_note'"
                ).fetchone():
                    return [] if item is None else None
                allnotes = db.execute(
                    "SELECT id,rev,data FROM wb_minutes_note WHERE project=? AND mid=? AND owner=? ORDER BY id",
                    (p["project_id"], mid, p["id"]),
                ).fetchall()
                if item is None:
                    return [
                        r[0]
                        for r in allnotes
                        if json.loads(r[2]).get("text", "").strip()
                    ]
                for nid, revision, raw in allnotes:
                    d = json.loads(raw)
                    if nid == item and d.get("text", "").strip():
                        return {
                            "complete": True,
                            "title": m["title"],
                            "body": d["text"],
                            "offset_ms": d.get("offset_ms"),
                            "sections": {},
                            "revision": revision,
                        }
                raise LiveError("手记不存在或没有内容", 404)
        raise LiveError("不支持的内容类别", 400)

    def _project_minutes(self, principal, mid, v=None):
        if v and v.get("shared"):
            try:
                return self.minutes(principal, mid, include_local_speakers=False)
            except TypeError:
                pass
        return self.minutes(principal, mid)

    @staticmethod
    def _exportable_projection(doc, *, kind, automatic):
        if doc.get("complete") is True:
            return True
        return (
            not automatic
            and kind in ("minutes", "personal", "verification")
            and bool(doc.get("run"))
        )

    def _current(self, p, mid, kind, item, v=None):
        if kind == "minutes" and item == "draft":
            from live.minutes_service import read_draft, select_meeting
            from live.transcript_reading_archive import _coverage_incomplete
            require(v and self.wb.capabilities.get("minutes_v2"),
                    "纪要正文导出尚未启用。", 403)
            with self.store.read_transaction(fenced=True) as db:
                m = select_meeting(self.wb, db, p, mid, True)
                draft = read_draft(self.wb, db, m, p["id"])
                require(draft and bool(draft["markdown"].strip()), "没有可导出的当前正文。", 409)
                return {"title": m["title"], "revision": draft["revision"], "draft": draft["markdown"],
                        "manual": bool(draft["manual"]), "basis_stale": bool(draft["stale"]),
                        "transcript_gaps": bool(_coverage_incomplete(m)), "complete": True, "sections": {}}
        return (
            self._special(p, mid, kind, item)
            if kind in ("note", "transcript")
            else self._project_minutes(p, mid, v)
        )

    def after_note(self, p, mid):
        with self.store.read_transaction(fenced=True) as db:
            self.owner(db, p)
            m = self.wb._meeting(db, p, mid)
            vs = [
                v
                for v in scoped(db, GRANT, p)
                if "note" in v["outputs"]
                and v["auto"]
                and v["enabled"]
                and not v["paused"]
                and not v["shared"]
                and v["auto_since"] is not None
                and m["created_at"] >= v["auto_since"]
            ]
        for v in vs:
            try:
                self.export(
                    p,
                    mid,
                    {"vault_id": v["id"], "mode": "publish", "kinds": ["note"]},
                    automatic=True,
                )
            except (LiveError, OSError):
                pass

    def export_request(self, p, mid, value):
        require(isinstance(value, dict), "操作参数无效", 400)
        req = {k: v for k, v in value.items() if k != "receipt"}
        vid = req.get("vault_id")
        mode = req.get("mode")
        if mode == "preview":
            now = timestamp()
            result = self.export(p, mid, req, clock=now)
            frozen = result.pop("_frozen")
            with self.store.transaction() as db:
                self.grant(db, p, vid)
                rid = secrets.token_hex(20)
                db.execute(
                    "DELETE FROM records WHERE kind=? AND json_extract(data,'$.until')<=?",
                    (PREVIEW, time.time()),
                )
                self.store._put(
                    db,
                    PREVIEW,
                    rid,
                    {
                        **tags(p),
                        "meeting_id": mid,
                        "vault_id": vid,
                        "epoch": result.pop("_epoch"),
                        "kinds": req.get("kinds"),
                        "draft_revision": req.get("draft_revision"),
                        "frozen": frozen,
                        "clock": now,
                        "until": time.time() + 300,
                        "id": rid,
                    },
                )
            result.update(receipt=rid)
            return result
        require(
            mode == "publish"
            and isinstance(value.get("receipt"), str)
            and bool(value["receipt"]),
            "请先预览并确认同一组内容",
            409,
        )
        with self.store.read_transaction(fenced=True) as db:
            grant = self.grant(db, p, vid)
            prev = self.store._get(db, PREVIEW, value["receipt"])
            require(
                (
                    prev["owner"],
                    prev["project_id"],
                    prev["meeting_id"],
                    prev["vault_id"],
                    prev["epoch"],
                    prev["kinds"],
                )
                == (
                    p["id"],
                    p["project_id"],
                    mid,
                    vid,
                    grant["epoch"],
                    req.get("kinds"),
                )
                and prev.get("draft_revision") == req.get("draft_revision")
                and time.time() < prev["until"],
                "预览已过期或授权范围已改变",
                409,
            )
        check = self.export(p, mid, {**req, "mode": "preview"}, clock=prev["clock"])
        require(
            check["_frozen"] == prev["frozen"], "内容或文件范围已改变，请重新预览", 409
        )
        return self.export(
            p,
            mid,
            req,
            clock=prev["clock"],
            required=prev["frozen"],
            epoch=prev["epoch"],
        )

    def export(
        self,
        principal,
        mid,
        value,
        automatic=False,
        *,
        clock=None,
        required=None,
        epoch=None,
    ):
        require(
            isinstance(value, dict)
            and not value.keys() - {"vault_id", "mode", "kinds", "draft_revision"},
            "导出请求无效",
            400,
        )
        vid, mode = value.get("vault_id"), value.get("mode")
        require(
            isinstance(vid, str) and mode in ("preview", "publish"),
            "请选择库及操作",
            400,
        )
        with self.store.read_transaction(fenced=True) as db:
            self.wb._meeting(db, principal, mid)
            v = self.grant(db, principal, vid)
        kinds = subset(
            value.get("kinds", [k for k in AUTO_OUTPUTS if k in v["outputs"]]),
            AUTO_OUTPUTS,
        )
        require(bool(kinds), "未选择导出类别", 400)
        # A saved private note or finalized transcript needs no model output. Resolve only selected classes.
        projection = None
        draft = "draft_revision" in value
        if draft:
            require(not automatic and set(kinds) == {"minutes"} and type(value["draft_revision"]) is int
                    and (mode == "preview" or required is not None), "请单独预览纪要正文。", 409)
            projection = self._current(principal, mid, "minutes", "draft", v)
            require(projection["revision"] == value["draft_revision"], "正文已变化，请重新预览。", 409)
        elif set(kinds) - {"note", "transcript", "audio"}:
            projection = self._project_minutes(principal, mid, v)
            derived_kinds = set(kinds) - {"note", "transcript", "audio"}
            require(
                all(self._exportable_projection(projection, kind=k, automatic=automatic) for k in derived_kinds)
                and type(projection.get("revision")) is int,
                "本场会后事实未生成或不完整，没有写出文件",
                409,
            )
        from live import obsidian_retry as retry

        def deferred(kind,item):
            return automatic and mode=="publish" and retry.pending(self,principal,mid,vid,kind,item,v["epoch"])

        def defer_if_busy(kind,item,exc):
            if automatic and mode=="publish":
                retry.schedule(self,principal,mid,vid,kind,item,v["epoch"],exc)

        def finished(kind,item):
            if mode=="publish" and retry.pending(self,principal,mid,vid,kind,item,v["epoch"]):
                retry.clear(self,principal,mid,vid,kind,item,v["epoch"])
        items = []
        frozen = {}
        temporary_anchors = {}
        # Process the transcript first. Its sealed preview can then be used in
        # the minutes preview, but publication must verify the actual file.
        output_order = [k for k in AUTO_OUTPUTS if k in kinds]
        if "transcript" in kinds and "minutes" in kinds:
            output_order.remove("transcript")
            output_order.insert(0, "transcript")
        transcript_preview = None
        for kind in output_order:
            try:
                with self.store.read_transaction(fenced=True) as db:
                    self._scope(db, principal, mid, vid, kind, automatic)
            except (LiveError, OSError) as exc:
                if automatic and mode == "publish":
                    message = str(exc) if isinstance(exc, LiveError) else "授权范围不可用"
                    items.append({"kind": kind, "state": "blocked", "message": message})
                    continue
                raise
            if kind == "audio":
                tracks = self.audio.tracks(principal, mid)
                if required is not None:
                    actual_audio_keys = {"audio:" + t for t in tracks}
                    expected_audio_keys = {k for k in required if k.startswith("audio:")}
                    require(
                        actual_audio_keys == expected_audio_keys,
                        "内容或文件范围已改变，请重新预览",
                        409,
                    )
                if not tracks:
                    items.append(
                        {
                            "kind": "audio",
                            "state": "empty",
                            "message": "本场没有可核对的原音轨。",
                        }
                    )
                for track in tracks:
                    key = "audio:" + track
                    if required is not None:
                        require(key in required, "内容或文件范围已改变，请重新预览", 409)
                        expected_audio_seal = required[key]
                    else:
                        expected_audio_seal = None
                    if deferred(kind,track):
                        items.append({"kind":kind,"state":"blocked","message":"此轨在等待有界重试或人工核对。"})
                        continue
                    try:
                        one = self.audio.write(
                            principal,
                            mid,
                            vid,
                            track,
                            mode,
                            automatic,
                            expected_audio_seal,
                        )
                        frozen[key] = one.pop("_seal")
                        finished(kind,track)
                    except (LiveError, OSError) as exc:
                        defer_if_busy(kind,track,exc)
                        message = (
                            str(exc)
                            if isinstance(exc, LiveError)
                            else "音轨位置或磁盘不可用，未确认写入"
                        )
                        one = {"kind": "audio", "state": "blocked", "message": message}
                        frozen[key] = opaque("blocked", message)
                    items.append(one)
                continue
            ids = self._special(principal, mid, "note") if kind == "note" else [None]
            if draft:
                ids = ["draft"]
            if kind == "note" and not ids:
                items.append(
                    {
                        "kind": kind,
                        "state": "empty",
                        "message": "本场没有已保存的本人手记。",
                    }
                )
            if kind == "verification":
                ids = [
                    str(f["id"])
                    for f in projection.get("sections", {}).get("verification", [])
                    if f.get("id")
                ]
                if not ids:
                    items.append(
                        {
                            "kind": kind,
                            "state": "empty",
                            "message": "本场没有可发布的问题查证。",
                        }
                    )
            if required is not None:
                actual_kind_keys = {kind + ":" + str(it or "") for it in ids}
                expected_kind_keys = {k for k in required if k.startswith(kind + ":")}
                require(
                    actual_kind_keys == expected_kind_keys,
                    "内容或文件范围已改变，请重新预览",
                    409,
                )
            for item in ids:
                doc = (
                    self._special(principal, mid, kind, item)
                    if kind in ("note", "transcript")
                    else projection
                )
                key = kind + ":" + str(item or "")
                if required is not None:
                    require(key in required, "内容或文件范围已改变，请重新预览", 409)
                    expected_seal = required[key]
                else:
                    expected_seal = None
                if deferred(kind,item):
                    items.append({"kind":kind,"state":"blocked","message":"此文件在等待有界重试或人工核对。"})
                    continue
                try:
                    one = self._export_one(
                        principal,
                        mid,
                        vid,
                        kind,
                        doc,
                        item,
                        mode,
                        automatic,
                        clock_override=clock,
                        overlay=temporary_anchors if mode == "preview" else None,
                        expected=expected_seal,
                        expected_epoch=epoch,
                        transcript_preview=transcript_preview if kind == "minutes" else None,
                    )
                except (LiveError, OSError) as exc:
                    defer_if_busy(kind,item,exc)
                    if automatic and mode == "publish":
                        message = str(exc) if isinstance(exc, LiveError) else "文件未核验"
                        items.append({"kind": kind, "state": "blocked", "message": message})
                        frozen[key] = opaque("blocked", message)
                        continue
                    if required is None or not items:
                        raise
                    items.append(
                        {
                            "kind": kind,
                            "state": "blocked",
                            "message": str(exc)
                            if isinstance(exc, LiveError)
                            else "文件未核验",
                        }
                    )
                    return {
                        "items": items,
                        "complete": False,
                        "local_only": True,
                        "message": "部分文件已处理，其余未完成，请重新预览。",
                    }
                finished(kind,item)
                frozen[key] = one.pop("_seal")
                items.append(one)
                if kind == "transcript" and one["state"] == "preview":
                    transcript_preview = one
        items.sort(key=lambda x: AUTO_OUTPUTS.index(x["kind"]))
        out = {
            "items": items,
            "local_only": True,
            "complete": all(x["state"] != "blocked" for x in items),
        }
        if required is not None and out["complete"]:
            require(
                set(frozen.keys()) == set(required.keys()),
                "内容或文件范围已改变，请重新预览",
                409,
            )
        if mode == "preview":
            out.update(_frozen=frozen, _epoch=v["epoch"])
        return out

    def _file_state(self, v, receipt):
        fs = VaultFS(v["root"], v["identity"])
        try:
            content, identity = fs.read(receipt["path"], expected=None)
        except FileNotFoundError as exc:
            raise LiveError("旧文件已移走或删除；本次不会重建，请先重连", 409) from exc
        if identity == receipt["file_id"]:
            return fingerprint(content) != receipt["hash"], content
        # Tolerate normal in-place atomic saves (write tmp + rename) on Markdown
        # notes when the file remains a regular single-link file owned by the user
        # in the same vault and its YAML frontmatter unambiguously matches vera_id.
        # Stranger replacements, audio files, or duplicate vera_id copies still block.
        require(receipt.get("kind") != "audio", "库文件标识变更，请手动重连", 409)
        header_id = frontmatter_vera_id(content)
        header_series_vals = frontmatter_all_scalars(
            content, "vera_series", allow_unclosed=False
        )
        require(
            header_id == receipt["id"]
            and (
                len(header_series_vals) == 0
                or (
                    len(header_series_vals) == 1
                    and (
                        not receipt.get("series")
                        or header_series_vals[0] == receipt["series"]
                    )
                )
            ),
            "库文件标识变更，请手动重连",
            409,
        )
        parts = components(receipt["path"])
        parent_rel = "/".join(parts[:-1]) or None
        category_root = v.get("folders", {}).get(receipt.get("kind"), v.get("folder"))
        scan_roots = []
        for root in (category_root, parent_rel, *(v.get("match_folders") or ())):
            if root and root not in scan_roots:
                scan_roots.append(root)
        # Walk every authorized root (export folder + subfolders + match_folders) so
        # a duplicate vera_id copy placed in a subfolder cannot bypass detection.
        existing_roots = []
        for root in scan_roots:
            try:
                with fs.folder(root):
                    existing_roots.append(root)
            except (OSError, LiveError):
                continue
        cache = getattr(self, "_vera_id_cache", None)
        if cache is None:
            cache = _VeraIdHeaderCache()
            self._vera_id_cache = cache
        require(
            not cache.has_duplicate(
                fs, v["id"], existing_roots, receipt["path"], identity, receipt["id"]
            ),
            "检测到重复页标识，请先清理副本后手动重连",
            409,
        )
        return True, content

    @staticmethod
    def _export_knowledge_rows(db, p, vid, mid, series):
        # Use UNION ALL + Python dedup by record id so SQLite's MERGE (UNION)
        # sort-order heuristic never derails either branch off its target index.
        rows = db.execute(
            "SELECT id, data FROM records WHERE kind='wb_obsidian_artifact' "
            "AND json_extract(data,'$.meeting_id')=? "
            "AND json_extract(data,'$.project_id')=? "
            "AND json_extract(data,'$.owner')=? "
            "AND json_extract(data,'$.vault_id')=? "
            "UNION ALL "
            f"SELECT id, data FROM records WHERE {WB_OBS_ART_SERIES_WHERE} "
            "AND json_extract(data,'$.project_id')=? "
            "AND json_extract(data,'$.owner')=? "
            "AND json_extract(data,'$.vault_id')=? "
            "AND json_extract(data,'$.series')=?",
            (
                mid,
                p["project_id"],
                p["id"],
                vid,
                p["project_id"],
                p["id"],
                vid,
                series,
            ),
        ).fetchall()
        out, seen = [], set()
        for row_id, raw in rows:
            if row_id in seen:
                continue
            seen.add(row_id)
            out.append(json.loads(raw))
        return out

    def _transcript_target(self, p, mid, v, rows, preview):
        if "transcript" not in v["outputs"]:
            return None
        target = preview or max(
            (r for r in rows if r["kind"] == "transcript" and r["state"] == "written"
             and r["series"] == opaque(v["id"], mid, "transcript", None)),
            key=lambda r: r["rev"], default=None,
        )
        if not target:
            return None
        try:
            doc = self._special(p, mid, "transcript")
            if target["source_revision"] != doc["revision"]:
                return None
            if preview:
                sources = {
                    opaque(v["id"], mid, s["id"], s["revision"], "source")
                    for s in doc["transcript"]
                }
                return {"path": target["path"], "sources": sources}
            # Only untouched, receipt-matched transcript blocks are trustworthy.
            # A moved/edited page must not prevent a minutes-only export.
            if not self._file_state(v, target)[0]:
                return target
        except (LiveError, OSError):
            pass
        return None

    def _export_one(
        self,
        p,
        mid,
        vid,
        kind,
        note,
        item,
        mode,
        automatic,
        *,
        clock_override=None,
        overlay=None,
        expected=None,
        expected_epoch=None,
        transcript_preview=None,
    ):
        operation = (
            self.store.transaction
            if mode == "publish"
            else lambda: self.store.read_transaction(fenced=True)
        )
        series = (
            opaque(vid, "knowledge", note["group_id"])
            if kind == "knowledge" and "group_id" in note
            else opaque(vid, mid, kind, item)
        )
        with operation() as db:
            m, v = self._scope(db, p, mid, vid, kind, automatic)
            require(
                expected_epoch is None or expected_epoch == v["epoch"],
                "库配置已改变，请重新预览",
                409,
            )
            if not v.get("enabled"):
                raise LiveError("写入未授权", 403)
            current = self._current(p, mid, kind, item, v)
            require(
                current.get("revision") == note.get("revision")
                and self._exportable_projection(current, kind=kind, automatic=automatic),
                "会议投影已变，请重新预览",
                409,
            )
            if kind == "knowledge":
                rows = self._export_knowledge_rows(db, p, vid, mid, series)
            else:
                rows = scoped(db, ART, p, vid, meeting_id=mid)
            transcript_target = (
                self._transcript_target(p, mid, v, rows, transcript_preview if mode == "preview" else None)
                if kind == "minutes" else None
            )
            same = sorted(
                (r for r in rows if r["series"] == series), key=lambda r: r["rev"]
            )
            latest = next((r for r in reversed(same) if r["state"] == "written"), None)
            pending = next(
                (r for r in reversed(same) if r["state"] in ("intent", "blocked")), None
            )
            # Changing the renderer alone must not publish a new copy of a
            # user's historical meeting in the background.
            legacy_layout = (
                latest and kind in ("minutes", "transcript")
                and latest.get("reading_version", 0) < READING_VERSION
            )
            defer_upgrade = (
                automatic and legacy_layout and not pending
                and latest["source_revision"] == note["revision"]
            )
            edited = None
            if latest and kind == "knowledge" and "group_id" in note:
                from live.obsidian_relations import accessible

                try:
                    for origin in set(
                        latest.get("knowledge_sources", [latest["meeting_id"]])
                    ):
                        accessible(self, db, p, origin, v)
                except LiveError:
                    latest = None
            wanted = {
                taskid(vid, mid, str(fid))
                for entries in (note.get("sections") or {}).values()
                for row in entries
                if isinstance(row, dict)
                for fid in (row.get("id"), row.get("task_anchor_fid"))
                if fid
            }
            anchors = {}
            plain, plain_pages, old_labels = {}, {}, {}
            checked_ids, unkeyed, scanned = set(), set(), {}
            task_pages = {
                old["id"]: old
                for old in rows
                if old["state"] == "written"
                and old["meeting_id"] == mid
                and old["kind"] in ("minutes", "personal")
                and old["kind"] in v["outputs"]
            }
            known = {tid for old in task_pages.values() for tid in old.get("anchors", {})}
            owner_pages = {key for key, page in task_pages.items() if wanted.intersection(page.get("anchors", {}))}
            sibling_stamps = {}

            def read_task_page(page):
                nonlocal edited
                # The sole original owner is rehashed at commit. For siblings,
                # take a cheap stamp *before* reading to catch concurrent edits.
                if page["id"] in task_pages and owner_pages != {page["id"]}:
                    fs = VaultFS(v["root"], v["identity"])
                    sibling_stamps[page["path"]] = fs.file_stamp(page["path"])
                changed, raw = self._file_state(v, page)
                if page is latest:
                    edited = changed
                return changed, raw

            for old in rows:
                relevant = wanted.intersection(old.get("anchors", {}))
                if old["state"] != "written" or not relevant:
                    continue
                try:
                    old_bytes = read_task_page(old)[1] if old["id"] in task_pages else b""
                except (OSError, LiveError):
                    old_bytes = b""
                scanned[old["id"]] = bool(old_bytes)
                blocks = _task_blocks(old_bytes, known, checked_ids, unkeyed)
                for tid, target, proof in _published_task_blocks(old, old_bytes, relevant, blocks):
                    if tid in anchors:
                        plain.pop(tid, None)
                        target["missing"] = True
                    elif proof and old["kind"] in ("minutes", "personal"):
                        digest, old_labels[tid] = proof
                        plain[tid] = old["id"]
                        plain_pages[old["id"]] = (old, digest)
                    anchors[tid] = target
            candidates = {}
            if (
                plain
                and kind in ("minutes", "personal")
                and v.get("template_layout", {}).get("tasks", "checkbox") == "checkbox"
            ):
                for row in (note.get("sections") or {}).get("actions") or ():
                    if (
                        isinstance(row, dict)
                        and row.get("id")
                        and not row.get("task_anchor_fid")
                        and not row.get("requires_rebind")
                    ):
                        tid = taskid(vid, mid, str(row["id"]))
                        if tid in plain and tid not in (overlay or {}) and tid not in checked_ids:
                            label = normalized(rendered_text(row.get("text")))
                            if label and label not in unkeyed and old_labels[tid] not in unkeyed:
                                candidates[tid] = label
            if candidates:
                # Only proven migration candidates require checking sibling pages.
                # Publication time cannot exclude subsequent edits to an older
                # revision. Read each authorized page once, parse only edits.
                for old in task_pages.values():
                    if old["id"] in scanned:
                        if not scanned[old["id"]]:
                            candidates.clear()
                            break
                        continue
                    try:
                        changed, raw = read_task_page(old)
                    except (OSError, LiveError):
                        candidates.clear()
                        break
                    if changed:
                        _task_blocks(raw, known, checked_ids, unkeyed)
                for tid, label in candidates.items():
                    if tid not in checked_ids and label not in unkeyed and old_labels[tid] not in unkeyed:
                        anchors.pop(tid, None)
            if edited is None:
                edited = self._file_state(v, latest)[0] if latest else False
            if overlay is not None:
                anchors.update(overlay)
            rev = latest["rev"] + 1 if latest else 1
            if kind == "knowledge" and "group_id" in note:
                floor = db.execute(
                    "SELECT data FROM records WHERE kind='wb_obsidian_counter' AND id=?",
                    (series,),
                ).fetchone()
                rev = (
                    pending["rev"]
                    if pending
                    else max(rev, (json.loads(floor[0])["last"] + 1) if floor else 1)
                )
            # If a pending same-series intent exists, never skip its revision or automatically create another file.
            if pending:
                require(
                    pending["state"] == "intent",
                    "上次发布未确认，需要核对后再继续",
                    409,
                )
                require(
                    pending["rev"] == rev
                    and pending["epoch"] == v["epoch"]
                    and pending["source_revision"] == note["revision"],
                    "有未确认的旧发布；不会向新目标补写",
                    409,
                )
            path_prefix = v["folders"].get(kind, v["folder"])
            clock = pending["clock"] if pending else (clock_override or timestamp())
            day = (
                datetime.fromtimestamp(m["created_at"]).astimezone().date().isoformat()
            )
            style = v.get("template_layout", {})
            date_style = style.get("date_style", "iso")
            stamp = (
                day
                if date_style == "iso"
                else day[:4] + "年" + day[5:7] + "月" + day[8:] + "日"
                if date_style == "cn"
                else ""
            )
            prefix = style.get("title_prefix", "")
            name = " ".join(
                x
                for x in (
                    stamp,
                    safe_label(prefix + " " + note["title"]),
                    OUTPUT_NAMES[kind],
                    series[:9],
                    "r" + str(rev) + ".md",
                )
                if x
            )
            path = path_prefix + "/" + name
            from live.obsidian_relations import projected

            bindings = projected(self, db, p, mid, v)
            # Hash the semantic payload independently of timestamps, rev, previous file or anchor ownership.
            secs = note.get("sections") or {}
            targetsecs = (
                {
                    "verification": [
                        i
                        for i in secs.get("verification", [])
                        if str(i.get("id")) == item
                    ]
                }
                if kind == "verification"
                else {
                    k: rows_
                    for k, rows_ in secs.items()
                    if kind == "personal" or k != "personal"
                }
            )
            if kind == "note":
                targetsecs = [note["body"], note.get("offset_ms")]
            if kind == "minutes" and item == "draft":
                targetsecs = [note["draft"], note["revision"]]
            if kind == "transcript":
                targetsecs = note["revision"]
            if kind == "knowledge":
                if "group_id" in note:
                    from live.obsidian_knowledge import Knowledge

                    Knowledge(self).assert_live(db, p, mid, v, note)
                targetsecs = note["knowledge"]["source_hash"]
                require(
                    self.store._get(db, KNOW, note["decision_id"])["state"]
                    == "accepted",
                    "未获知识发布许可",
                    403,
                )
            semantic = fingerprint(
                json.dumps(
                    [
                        note["title"],
                        targetsecs,
                        kind,
                        bindings,
                        v["quotes"],
                        v["template"],
                        v["template_sections"],
                        v.get("template_layout", {}),
                        path_prefix,
                    ],
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ).encode()
            )
            # Some old checkbox-layout pages already link to a plain block.
            # Refresh both the owner and linked outputs once, even at the same revision.
            if kind in ("minutes", "personal"):
                migrated = (plain.keys() - anchors.keys()) | {
                    tid for tid, target in anchors.items() if tid in wanted and target.get("replaces_plain")
                }
                missing = [tid for tid, target in anchors.items() if target.get("missing")]
                if migrated or missing:
                    semantic = fingerprint(json.dumps([semantic, sorted(migrated), sorted(missing)]).encode())
            if not defer_upgrade and (transcript_target or note.get("transcript_gaps")):
                semantic = fingerprint(json.dumps([
                    semantic, bool(note.get("transcript_gaps")),
                    transcript_target["path"] if transcript_target else None,
                ]).encode())
            upgrade = legacy_layout and kind == "minutes" and not automatic
            if latest and not pending and not upgrade and latest["semantic"] == semantic:
                seal = opaque(
                    "unchanged", latest["id"], semantic, latest["hash"], edited
                )
                require(
                    expected is None or expected == seal, "原页已变化，请重新预览", 409
                )
                return {
                    "_seal": seal,
                    "kind": kind,
                    "state": "unchanged",
                    "id": latest["id"],
                    "path": latest["path"],
                    "rev": latest["rev"],
                    "edited": edited,
                    "source_revision": latest.get("source_revision"),
                }
            content, newanchors, links = render(
                note,
                mid=mid,
                vault=v,
                series=series,
                rev=rev,
                kind=kind,
                source=note["revision"],
                path=path,
                clock=clock,
                previous=latest["path"] if latest else None,
                edited=edited,
                task_anchors=anchors,
                allow_new_tasks=(
                    kind in ("minutes", "personal")
                    and note.get("complete") is True
                    and not note.get("basis_stale")
                ),
                sections_order=v["template_sections"],
                only_fact=item,
                bindings=bindings,
                transcript_target=transcript_target,
            )
            transfers = {}
            for tid in newanchors.keys() & plain.keys():
                transfers.setdefault(plain[tid], set()).add(tid)
                newanchors[tid]["replaces_plain"] = True
            data = content.encode()
            seal = opaque(
                "publish",
                v["epoch"],
                note["revision"],
                path,
                fingerprint(data),
                semantic,
            )
            require(
                expected is None or seal == expected,
                "导出字节或目标已变化，请重新预览",
                409,
            )
            if mode == "preview":
                if overlay is not None:
                    overlay.update(newanchors)
                return {
                    "_seal": seal,
                    "kind": kind,
                    "state": "preview",
                    "path": path,
                    "previous_path": latest["path"] if latest else None,
                    "content": content,
                    "rev": rev,
                    "bytes": len(data),
                    "edited": edited,
                    "source_revision": note["revision"],
                }
            rec = pending or {
                **tags(p),
                "id": opaque(series, rev),
                "meeting_id": mid,
                "vault_id": vid,
                "series": series,
                "kind": kind,
                "epoch": v["epoch"],
                "clock": clock,
                "rev": rev,
                "state": "intent",
                "source_revision": note["revision"],
                "path": path,
                "hash": fingerprint(data),
                "semantic": semantic,
                "anchors": newanchors,
                **({"draft": True} if kind == "minutes" and item == "draft" else {}),
                "sources": links,
                **({"reading_version": READING_VERSION} if kind in ("minutes", "transcript") else {}),
                "meeting_token": opaque(vid, mid, "meeting"),
                "stage": ".vera-" + secrets.token_hex(12) + ".tmp",
            }
            require(
                rec["hash"] == fingerprint(data) and rec["path"] == path,
                "待发布文件已改变，需先处理旧记录",
                409,
            )
            if not pending and newanchors:
                from live import obsidian_retry as retry

                conflicting = [
                    other
                    for other in rows
                    if other["id"] != rec["id"]
                    and other["meeting_id"] == mid
                    and (
                        other["state"] in ("written", "intent")
                        or other.get("phase") == "publishing"
                    )
                    and set(other.get("anchors", {})).intersection(newanchors).difference(
                        transfers.get(other["id"], ())
                    )
                ]
                if conflicting:
                    if automatic and mode == "publish" and any(
                        other["state"] == "intent"
                        and db.execute(
                            "SELECT 1 FROM records WHERE kind=? AND id=?",
                            (
                                retry.KIND,
                                retry.identity(
                                    p, mid, vid, other["kind"], None, v["epoch"]
                                ),
                            ),
                        ).fetchone()
                        is not None
                        for other in conflicting
                    ):
                        raise OSError(
                            errno.EAGAIN, "waiting for primary task anchor retry"
                        )
                    raise LiveError("另一文件已预约同一任务，需核对首次位置", 409)
            if not pending:
                if kind == "knowledge" and "group_id" in note:
                    rec.update(
                        knowledge_sources=note["knowledge"]["source_mids"],
                        knowledge_group=note["group_id"],
                    )
                    self.store._put(
                        db,
                        "wb_obsidian_counter",
                        series,
                        {**tags(p), "vault_id": vid, "last": rev},
                    )
                self.store._put(db, ART, rec["id"], rec)

        # Persist an empty stage's identity BEFORE any private bytes are written to it.
        # The same ACL + generation is revalidated under a write transaction at every handoff.
        def owned(db):
            _, v = self._scope(db, p, mid, vid, kind, automatic)
            require(
                projected(self, db, p, mid, v) == bindings,
                "实体或历史页授权已变化，停止写出并重新预览",
                409,
            )
            r = self.store._get(db, ART, rec["id"])
            current = self._current(p, mid, kind, item, v)
            require(
                v["epoch"] == r["epoch"]
                and self._exportable_projection(current, kind=kind, automatic=automatic)
                and r["source_revision"] == current.get("revision"),
                "授权或来源已变化，停止写入",
                409,
            )
            if kind == "knowledge":
                if "group_id" in note:
                    from live.obsidian_knowledge import Knowledge

                    Knowledge(self).assert_live(db, p, mid, v, note)
                require(
                    self.store._get(db, KNOW, note["decision_id"])["state"]
                    == "accepted",
                    "知识发布授权已变更",
                    403,
                )
            return r, VaultFS(v["root"], v["identity"])

        def saved(r):
            return {
                "_seal": seal,
                "kind": kind,
                "state": "unchanged",
                "id": r["id"],
                "path": r["path"],
                "rev": r["rev"],
                "edited": edited,
                "source_revision": r["source_revision"],
                "local_only": True,
            }

        with self.store.transaction() as db:
            r, fs = owned(db)
            if r["state"] == "written":
                self._file_state(v, r)
                return saved(r)
            if r.get("phase", "reserved") == "reserved":
                with fs.folder(path_prefix, create=True) as fd:
                    fs.same_folder(path_prefix, fd)
                    try:
                        r["stage_id"] = fs.allocate_stage(fd, r["stage"])
                    except FileExistsError as exc:
                        raise LiveError(
                            "有未确认的暂存文件，不读取也不覆盖，请人工核对", 409
                        ) from exc
                r["phase"] = "allocated"
                self.store._put(db, ART, r["id"], r)
        with self.store.transaction() as db:
            r, fs = owned(db)
            if r["state"] == "written":
                return saved(r)
            if r["phase"] == "allocated":
                with fs.folder(path_prefix) as fd:
                    fs.fill_stage(fd, r["stage"], r["stage_id"], data)
                    fs.same_folder(path_prefix, fd)
                r["phase"] = "prepared"
                self.store._put(db, ART, r["id"], r)
        this_call_will_publish = False
        with self.store.transaction() as db:
            r, fs = owned(db)
            if r["state"] == "written":
                return saved(r)
            if r["phase"] == "prepared":
                # Include prior durable publication intents, not only confirmed receipts.
                if r.get("anchors"):
                    existing = {
                        a
                        for other in scoped(db, ART, p, vid, meeting_id=mid)
                        if other["id"] != r["id"]
                        and (
                            other["state"] == "written"
                            or other.get("phase") == "publishing"
                        )
                        for a in other.get("anchors", {})
                        if a not in transfers.get(other["id"], ())
                    }
                    require(
                        not existing.intersection(r["anchors"]),
                        "另一文件已预约同一任务，需核对首次位置",
                        409,
                    )
                r["phase"] = "publishing"
                self.store._put(db, ART, r["id"], r)
                this_call_will_publish = True
        with self.store.transaction() as db:
            r, fs = owned(db)
            if r["state"] == "written":
                return saved(r)
            require(r["phase"] == "publishing", "发布状态需要人工核对", 409)
            if transcript_target:
                require(
                    self.store._get(db, ART, transcript_target["id"]) == transcript_target
                    and not self._file_state(v, transcript_target)[0]
                    and self._special(p, mid, "transcript")["revision"] == transcript_target["source_revision"],
                    "转写页已变化，请重新预览", 409,
                )
            # Relinquish only the proven plain block in the transaction that
            # verifies the new file. Failed writes retain the original receipt.
            if transfers:
                for sibling, stamp in sibling_stamps.items():
                    try:
                        require(fs.file_stamp(sibling) == stamp, "相关任务页已变化，请重新预览", 409)
                    except OSError as exc:
                        raise LiveError("相关任务页已变化，请重新预览", 409) from exc
            for old_id, blocks in transfers.items():
                previous = self.store._get(db, ART, old_id)
                observed, digest = plain_pages[old_id]
                require(
                    previous == observed and fingerprint(self._file_state(v, previous)[1]) == digest,
                    "原任务页已变化，请核对后重新预览",
                    409,
                )
                for tid in blocks:
                    del previous["anchors"][tid]
                self.store._put(db, ART, old_id, previous)
            with fs.folder(path_prefix) as fd:
                try:
                    destination = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    destination = None
                if destination is None:
                    try:
                        st = os.stat(r["stage"], dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError as exc:
                        raise LiveError(
                            "发布结果未知或原页已移走，请手动核对；没有补写", 409
                        ) from exc
                    require(
                        [st.st_dev, st.st_ino] == r["stage_id"] and st.st_nlink == 1,
                        "暂存标识改变，未发布",
                        409,
                    )
                    # After a restart, resume only from the journalled file with its exact prepared bytes.
                    if not this_call_will_publish:
                        require(st.st_size == len(data), "暂存不完整，未补写", 409)
                        fs.fill_stage(fd, r["stage"], r["stage_id"], data)
                    fs.same_folder(path_prefix, fd)
                    try:
                        exclusive_move(fd, r["stage"], name)
                    except FileExistsError as exc:
                        raise LiveError("同名文件已存在，不会打开或覆盖", 409) from exc
                    os.fsync(fd)
                elif [destination.st_dev, destination.st_ino] != r["stage_id"]:
                    raise LiveError("同名文件已存在，不会打开或覆盖", 409)
            try:
                found, ident = fs.read(path, expected=r["stage_id"])
            except FileNotFoundError as exc:
                raise LiveError(
                    "发布结果未知或原页已移走，请手动核对；没有补写", 409
                ) from exc
            require(
                fingerprint(found) == r["hash"],
                "未核实唯一且同文的原页，不能补回执",
                409,
            )
            from live.obsidian_query import body_lines

            from live.obsidian_suppression import line_hashes as denied_hashes

            r.update(
                state="written",
                phase="verified",
                file_id=ident,
                verified_at=timestamp(),
                line_hashes=sorted(
                    {h for _, line in body_lines(found) for h in denied_hashes(line)}
                ),
            )
            self.store._put(db, ART, r["id"], r)
        return {
            "_seal": seal,
            "kind": kind,
            "state": "written",
            "id": r["id"],
            "path": r["path"],
            "rev": r["rev"],
            "bytes": len(data),
            "edited": edited,
            "source_revision": r["source_revision"],
            "local_only": True,
        }
