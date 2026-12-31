"""Transactional local state for structured minutes. No model or filesystem traversal."""

from __future__ import annotations

from collections import OrderedDict
import copy
from itertools import chain
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from uuid import uuid4

from flask import g, jsonify, request
from live.meeting_archive import final_segments
from live.minutes_document import (
    document_file, document_owner, has_document, plan_document, publish_document, set_document_privacy,
)
from live.minutes_pipeline import (
    PUBLISHABLE_FIELD_LABELS,
    READING_PASS,
    SECTIONS,
    SECTION_KIND,
    ROLE_KEYS,
    active_status,
    draft_input_limit,
    priority,
    stable,
    width,
)
from live.store import LiveError, database_files_signature, encode, match_if_none_match, require
from live.minutes_restore import check_current
from live.minutes_reading import fold_pending, metric_cells, reading_payload, reading_sections
from live import minutes_budget as fees

TABLES = {
    **fees.TABLES,
    "draft": """project TEXT, mid TEXT, owner TEXT, rev INTEGER NOT NULL, input TEXT NOT NULL,
          body TEXT NOT NULL, manual INTEGER NOT NULL, suggestion TEXT, suggestion_input TEXT,
          PRIMARY KEY(project,mid,owner)""",
    "run": """project TEXT, mid TEXT, run TEXT, input TEXT NOT NULL, coverage TEXT NOT NULL, created REAL,
          PRIMARY KEY(project,mid,run)""",
    "head": """project TEXT, mid TEXT, run TEXT, rev INTEGER NOT NULL, PRIMARY KEY(project,mid)""",
    "fact": """project TEXT, mid TEXT, run TEXT, id TEXT, ord INTEGER NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(project,mid,run,id)""",
    "page": """project TEXT, mid TEXT, scope TEXT, pass TEXT, ix INTEGER, data TEXT NOT NULL,
          PRIMARY KEY(project,mid,scope,pass,ix)""",
    "edit": """project TEXT, mid TEXT, id TEXT, owner TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL,
          rev INTEGER NOT NULL, data TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(project,mid,id)""",
    "note": """project TEXT, mid TEXT, owner TEXT, id TEXT, rev INTEGER NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(project,mid,owner,id)""",
}
LABELS = {
    "focus": "全场重点",
    "overview": "概述",
    "discussion": "讨论",
    "positions": "各方观点",
    "needs": "需求与回应",
    "decisions": "明确决定",
    "actions": "全部工作",
    "questions": "未决问题",
    "verification": "查证",
    "materials": "相关资料",
    "definition": "定义",
    "principle": "原则",
    "method": "方法",
    "sources": "原话索引",
    "personal": "与我相关",
}
FIELD_LABELS = PUBLISHABLE_FIELD_LABELS
STATUSES = {
    "stated": "陈述",
    "proposed": "提议待定",
    "assigned": "已指派",
    "accepted": "已认领",
    "conditional": "有条件",
    "done": "已完成",
    "cancelled": "已取消",
    "superseded": "已替代",
    "disputed": "待核实",
}
EDIT_FIELDS = {
    "lead",
    "assigned",
    "accepted",
    "assist",
    "team",
    "initiated",
    "recipient",
    "condition",
    "scope",
    "due",
    "text",
    "status",
    "speaker",
    "quantity",
    "polarity",
}
KEY = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_MINUTES_CACHE_MAXSIZE = 32

# The source consists of final segments, their recording order, and verified
# question cards. Internal minutes/Obsidian writes must not evict this cache.
_MINUTES_SOURCE_SEQ_TRIGGERS = {
    "trg_wb_min_src_ins": """CREATE TRIGGER trg_wb_min_src_ins AFTER INSERT ON records
        WHEN (NEW.kind='wb_segment' AND coalesce(json_extract(NEW.data,'$.type'),'')!='transcript.interim')
          OR NEW.kind IN ('wb_question','wb_meeting')
        BEGIN UPDATE wb_minutes_source_seq SET seq=seq+1 WHERE singleton=1; END""",
    "trg_wb_min_src_upd": """CREATE TRIGGER trg_wb_min_src_upd AFTER UPDATE ON records
        WHEN (NEW.kind='wb_segment' AND coalesce(json_extract(NEW.data,'$.type'),'')!='transcript.interim')
          OR (OLD.kind='wb_segment' AND coalesce(json_extract(OLD.data,'$.type'),'')!='transcript.interim')
          OR NEW.kind='wb_question' OR OLD.kind='wb_question'
          OR (OLD.kind='wb_meeting' AND NEW.kind='wb_meeting' AND (
              OLD.id<>NEW.id
              OR json_extract(OLD.data,'$.project_id') IS NOT json_extract(NEW.data,'$.project_id')
              OR json_extract(OLD.data,'$.recordings') IS NOT json_extract(NEW.data,'$.recordings')
              OR json_extract(OLD.data,'$.state') IS NOT json_extract(NEW.data,'$.state')
              OR json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
              OR json_extract(OLD.data,'$.permissions') IS NOT json_extract(NEW.data,'$.permissions')
              OR json_extract(OLD.data,'$.capture_epochs') IS NOT json_extract(NEW.data,'$.capture_epochs')
          ))
          OR (OLD.kind='wb_meeting' AND NEW.kind<>'wb_meeting')
          OR (OLD.kind<>'wb_meeting' AND NEW.kind='wb_meeting')
        BEGIN UPDATE wb_minutes_source_seq SET seq=seq+1 WHERE singleton=1; END""",
    "trg_wb_min_src_del": """CREATE TRIGGER trg_wb_min_src_del AFTER DELETE ON records
        WHEN (OLD.kind='wb_segment' AND coalesce(json_extract(OLD.data,'$.type'),'')!='transcript.interim')
          OR OLD.kind IN ('wb_question','wb_meeting')
        BEGIN UPDATE wb_minutes_source_seq SET seq=seq+1 WHERE singleton=1; END""",
}


class _ProjectionFlight:
    __slots__ = ("event", "results", "parts", "cacheable", "error", "leader_local")

    def __init__(self, leader_local):
        self.leader_local = leader_local
        self.event = threading.Event()
        self.results = {}
        self.parts = None
        self.cacheable = False
        self.error = None


class _MinutesQueryCache:
    _VOLATILE_BUCKETS = ("projection", "snapshot", "transcript_digest", "budget_stats")

    def __init__(self, maxsize=_MINUTES_CACHE_MAXSIZE):
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight: dict[tuple, _ProjectionFlight] = {}
        self._conn_dv: dict[int, int] = {}
        self._last_wv: int | None = None
        self._last_probe_dv: int | None = None
        self._ext_epoch: int = 0
        self._buckets = {
            "projection": OrderedDict(),
            "snapshot": OrderedDict(),
            "transcript_digest": OrderedDict(),
            "snapshot_src": OrderedDict(),
            "transcript_digest_src": OrderedDict(),
            "budget_stats": OrderedDict(),
        }

    def observe_versions(self, store, db, entry_wv: int) -> int:
        """Return a connection-independent external-change epoch without mutating store.write_version."""
        conn_dv = db.execute("PRAGMA data_version").fetchone()[0]
        probe_fn = getattr(store, "_read_probe_data_version", None)
        has_probe = probe_fn is not None
        probe_dv = None
        if has_probe:
            probe_lock = getattr(store, "_version_probe_lock", None)
            if probe_lock is not None:
                with probe_lock:
                    probe_dv = probe_fn()
            else:
                probe_dv = probe_fn()
        with self._lock:
            if self._last_wv is not None and entry_wv < self._last_wv:
                return self._ext_epoch
            changed = False
            if self._last_wv is not None and entry_wv == self._last_wv:
                prev_conn_dv = self._conn_dv.get(id(db))
                if prev_conn_dv is not None and conn_dv != prev_conn_dv:
                    changed = True
                if has_probe and (
                    probe_dv is None
                    or self._last_probe_dv is None
                    or probe_dv != self._last_probe_dv
                ):
                    changed = True
            if self._last_wv != entry_wv:
                self._conn_dv.clear()
                self._last_wv = entry_wv
            self._conn_dv[id(db)] = conn_dv
            if len(self._conn_dv) > 64:
                self._conn_dv.clear()
                self._conn_dv[id(db)] = conn_dv
            if has_probe:
                self._last_probe_dv = probe_dv
            if changed:
                self._ext_epoch += 1
                for store_bucket in self._buckets.values():
                    store_bucket.clear()
            return self._ext_epoch

    def get(self, bucket, key):
        with self._lock:
            store = self._buckets[bucket]
            if key not in store:
                return None
            store.move_to_end(key)
            return store[key]

    def put(self, bucket, key, value):
        with self._lock:
            store = self._buckets[bucket]
            store[key] = value
            store.move_to_end(key)
            while len(store) > self._maxsize:
                store.popitem(last=False)

    def clear_volatile(self):
        with self._lock:
            for name in self._VOLATILE_BUCKETS:
                self._buckets[name].clear()

    def clear(self):
        with self._lock:
            for store in self._buckets.values():
                store.clear()


def _store_minutes_cache(store):
    cache = getattr(store, "_minutes_query_cache", None)
    if cache is not None:
        return cache
    cache = _MinutesQueryCache()
    try:
        store._minutes_query_cache = cache
    except (AttributeError, TypeError):
        return None
    return cache


def _db_witness_token(wb, db):
    fence = getattr(wb.store, "_minutes_restore_fence", None)
    if fence is not None:
        return fence.token(db)
    return None


def _cache_probe(wb, db):
    store = wb.store
    tx_ctx = getattr(store, "tx_cache_context", None)
    info = tx_ctx(db) if tx_ctx else None
    if info is None:
        return None
    clean, entry_wv, entry_files = info
    if not clean or store.write_version != entry_wv:
        return None
    db_path = store._resolved_path
    files = database_files_signature(db_path)
    if files[0] is None or (entry_files is not None and entry_files != files):
        return None
    if getattr(db, "file_identity", None) != files[0][:2]:
        return None
    cache = _store_minutes_cache(store)
    if cache is None:
        return None
    ext_epoch = cache.observe_versions(store, db, entry_wv)
    disk_sig = (files, _db_witness_token(wb, db))
    return cache, db_path, ext_epoch, entry_wv, disk_sig


def _cache_still_valid(wb, db, db_path, write_version, disk_sig):
    store = wb.store
    info = store.tx_cache_context(db)
    if info is None or store.write_version != write_version:
        return False
    clean, entry_wv, entry_files = info
    if not clean or entry_wv != write_version:
        return False
    files = database_files_signature(db_path)
    if files[0] is None or getattr(db, "file_identity", None) != files[0][:2]:
        return False
    if entry_files is not None and entry_files != files:
        return False
    return (files, _db_witness_token(wb, db)) == disk_sig


def _read_source_seq(db):
    try:
        row = db.execute(
            """SELECT (SELECT seq FROM wb_minutes_source_seq WHERE singleton=1)
               WHERE (SELECT COUNT(*) FROM sqlite_master
                      WHERE type='trigger' AND tbl_name='records'
                        AND sql IN (?,?,?))=3""",
            tuple(_MINUTES_SOURCE_SEQ_TRIGGERS.values()),
        ).fetchone()
    except sqlite3.DatabaseError:
        return None
    if row is None or type(row[0]) is not int:
        return None
    return row[0]


def _source_cache_probe(wb, db):
    """Source-seq probe surviving self-written wb_minutes_*/wb_obsidian_* mutations.

    Must ONLY be called AFTER check_current(wb.store, db) passes. Falls back to
    _cache_probe() whenever triggers are absent, external writes occur, or the
    transaction already has uncommitted changes.
    """
    store = wb.store
    fence = getattr(store, "_minutes_restore_fence", None)
    if fence is None or fence.bootstrap_error:
        return None
    if getattr(db, "writable_blob_opened", False):
        return None
    tx_ctx = getattr(store, "tx_cache_context", None)
    info = tx_ctx(db) if tx_ctx else None
    if info is None:
        return None
    clean, entry_wv, entry_files = info
    if not clean or store.write_version != entry_wv:
        return None
    external_version = store.snapshot_external_version(db, passive=True)
    if external_version is None:
        return None
    db_path = store._resolved_path
    try:
        st = os.stat(db_path)
        stat_id = (st.st_dev, st.st_ino)
    except OSError:
        return None
    if getattr(db, "file_identity", None) != stat_id:
        return None
    if entry_files is not None and (entry_files[0] is None or entry_files[0][:2] != stat_id):
        return None
    source_seq = _read_source_seq(db)
    if source_seq is None:
        return None
    cache = _store_minutes_cache(store)
    if cache is None:
        return None
    witness_ok_fence_token = (id(fence), str(fence.authority), fence.file_name)
    return cache, db_path, stat_id, external_version, source_seq, entry_wv, witness_ok_fence_token


def _source_cache_still_valid(wb, db, db_path, stat_id, external_version, source_seq, entry_wv):
    store = wb.store
    if getattr(db, "writable_blob_opened", False):
        return False
    info = store.tx_cache_context(db)
    if info is None or store.write_version != entry_wv:
        return False
    clean, cur_wv, entry_files = info
    if not clean or cur_wv != entry_wv:
        return False
    if store.snapshot_external_version(db, passive=True) != external_version:
        return False
    try:
        st = os.stat(db_path)
        cur_stat_id = (st.st_dev, st.st_ino)
    except OSError:
        return False
    if cur_stat_id != stat_id:
        return False
    if getattr(db, "file_identity", None) != stat_id:
        return False
    if entry_files is not None and (entry_files[0] is None or entry_files[0][:2] != stat_id):
        return False
    return _read_source_seq(db) == source_seq


def _recordings_sig(m):
    return tuple((r.get("id"), r.get("started_at")) for r in (m.get("recordings") or ()))


def _speaker_fence_ok(wb, db):
    if getattr(wb.store, "_speaker_restore_fence", None) is not None:
        from live.speaker_restore_fence import speaker_state_current

        return int(bool(speaker_state_current(wb.store, db)))
    return 1


def _speaker_projection_state(wb, db):
    # Registration/teardown can change the owner-only overlay without a SQLite write.
    return _speaker_fence_ok(wb, db), getattr(wb, "speaker_attribution", None) is not None


def _budget_estimate_stats(wb, db, m):
    draft = m.get("summary", {}).get("minutes_mode") == "draft"
    model = wb.provider_settings.current.model if draft else None
    probe = _cache_probe(wb, db)
    if probe is not None:
        cache, db_path, data_version, write_version, disk_sig = probe
        key = (
            db_path,
            data_version,
            write_version,
            m["project_id"],
            m["id"],
            disk_sig,
            _recordings_sig(m),
            m.get("summary", {}).get("minutes_mode"),
            draft_input_limit(model),
        )
        hit = cache.get("budget_stats", key)
        if hit is not None:
            return hit
    has_meta = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_segment_meta'"
        ).fetchone()
        is not None
    )
    if (
        has_meta
        and db.execute(
            "SELECT 1 FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.final' LIMIT 1",
            (m["id"],),
        ).fetchone()
        is None
    ):
        stats = (0, 0)
    else:
        segments = final_segments(wb, db, m, include_disputed=True)
        stats = fees.segment_estimate_stats(segments, draft=draft, model=model)
    if probe is not None and _cache_still_valid(wb, db, db_path, write_version, disk_sig):
        cache.put("budget_stats", key, stats)
    return stats


def init(db):
    # Separate module epoch, since the shared database already owns user_version.
    # DDL and version marker are one transaction; never downgrade unfamiliar state.
    db.execute(
        "CREATE TABLE IF NOT EXISTS wb_minutes_schema(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL)"
    )
    row = db.execute("SELECT version FROM wb_minutes_schema WHERE id=1").fetchone()
    require(
        row is None or row[0] == 1, "本机纪要来自不兼容的更新版本，已停止写入。", 409
    )
    for table, definition in TABLES.items():
        db.execute(f"CREATE TABLE IF NOT EXISTS wb_minutes_{table}({definition})")
    db.execute("INSERT OR IGNORE INTO wb_minutes_schema(id,version) VALUES(1,1)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS wb_minutes_source_seq("
        "singleton INTEGER PRIMARY KEY CHECK(singleton=1),seq INTEGER NOT NULL)"
    )
    db.execute("INSERT OR IGNORE INTO wb_minutes_source_seq(singleton,seq) VALUES(1,0)")
    has_records = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
        ).fetchone()
        is not None
    )
    if has_records and _read_source_seq(db) is None:
        for name, sql in _MINUTES_SOURCE_SEQ_TRIGGERS.items():
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
            db.execute(sql)
        db.execute("UPDATE wb_minutes_source_seq SET seq=seq+1 WHERE singleton=1")


def forget(db, mid, project):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_head'"
    ).fetchone():
        return
    for table in TABLES:
        db.execute(
            f"DELETE FROM wb_minutes_{table} WHERE project=? AND mid=?", (project, mid)
        )


def select_meeting(wb, db, principal, mid, owner=False):
    raw = wb.store._get(db, "wb_meeting", mid)
    identity = wb.store._get(db, "member", principal["id"])
    require(identity["project_id"] == raw["project_id"], "会议不存在", 404)
    m = wb._meeting(db, principal, mid, owner)
    if wb.capabilities.get("minutes_v2") or getattr(wb.store, "_minutes_restore_fence", None) is not None:
        check_current(wb.store, db)
    if owner:
        wb.store._acl(db, principal, m["project_id"], {"owner"})
    require(m["state"] != "expired", "会议已过期", 409)
    return m


def active_minutes(wb, m):
    summary = m.get("summary") or {}
    return (wb.capabilities.get("minutes_v2") and m.get("state") == "ended"
            and summary.get("state") in {"pending", "running"}
            and (summary.get("minutes_v2_requested") or summary.get("attempt", {}).get("trigger") == "automatic"))


def head(db, m):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_head'"
    ).fetchone():
        return None
    return db.execute(
        "SELECT run,rev FROM wb_minutes_head WHERE project=? AND mid=?",
        (m["project_id"], m["id"]),
    ).fetchone()


# Only known fields whose *key* never marks local provenance can skip the
# general check. Their values can still contain nested legacy evidence.
_PUBLIC_CARD_KEYS = frozenset((
    "id", "meeting_id", "project_id", "title", "original_title", "original_target",
    "detection_context", "answer_context", "evidence_need", "version", "generation",
    "state", "stage", "origin", "manual_requested", "request_kind", "initial_request_kind",
    "defer_research", "public_query", "public_query_origin", "priority", "created_at",
    "updated_at", "basis_stale", "memory_used", "artifact_id", "web_search_requested",
    "external_fact", "grounding_quote", "lease_id", "auto_reconsidered_after_asr",
    "error", "error_code", "auto_query_pending", "superseded_by", "result", "source_refs",
    "transcript_dependencies", "anchor_ref", "history", "evidence_status", "answer",
    "brief", "claims", "sources", "uncertainty", "meeting_evidence", "model", "provider",
    "verified", "caveat", "segment_id", "revision", "quote", "start", "end", "source",
    "start_ms", "end_ms", "relation", "epoch", "disputed", "url", "read_status",
    "content_hash", "retrieved_at", "snippet", "domain", "site", "published_at",
    "author", "excerpt", "status", "http_status", "final_url", "content_type",
    "text", "summary", "rank", "score", "source_id", "confidence", "short_answer",
    "key_points", "claim_indices",
))
_RETRIEVED_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ][0-9:.+Z-]+")
_UNSAFE_URL_CHAR_RE = re.compile(r"[\s\x00-\x1f]")


def _question_has_local_material(q, has_local_material):
    """Check every container, including old revisions and nested metadata."""
    pending = [q]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if not item.keys() <= _PUBLIC_CARD_KEYS:
                # Includes 'kind' and all provenance markers. Delegate the
                # complete subtree so their meaning stays in one place.
                if has_local_material(item):
                    return True
                continue
            children = item.values()
        else:
            children = item
        for child in children:
            if isinstance(child, (dict, list, tuple)):
                pending.append(child)
    return False


def verified_cards(wb, db, m, segments):
    """Local join. A meeting statement is not proof provided by a public source.
    Never put cards, history, private notes or external material in the model prompt.
    """
    from live.meeting_archive import _summary_refs_current
    from live.meeting_references import has_local_material
    from live.search_providers import source_url
    from urllib.parse import urlsplit

    current = {x["id"]: x for x in segments if not x.get("transcript_disputed")}
    rows = []
    for q in wb._items(db, "wb_question", m["id"]):
        if (
            q.get("project_id") != m["project_id"]
            or q.get("meeting_id") != m["id"]
            or q.get("state") != "completed"
            or q.get("basis_stale")
            or q.get("evidence_need") != "public"
            or q.get("detection_context") != "meeting"
            or q.get("answer_context") != "no_memory"
            or q.get("memory_used")
        ):
            continue
        basis = q.get("source_refs", [])
        dependencies = q.get("transcript_dependencies", [])
        if (
            not basis
            or not isinstance(basis, (list, tuple))
            or not isinstance(dependencies, (list, tuple))
            or not _summary_refs_current([*basis, *dependencies], current)
        ):
            continue
        result = q.get("result") or {}
        if not isinstance(result, dict) or result.get("meeting_evidence"):
            continue
        sources = result.get("sources", [])
        brief = result.get("brief") or {}
        if not isinstance(brief, dict) or not isinstance(sources, (list, tuple)):
            continue
        if not all(isinstance(source, dict) for source in sources):
            continue
        if _question_has_local_material(q, has_local_material):
            continue
        refs = []
        for r in basis:
            x = current[r["segment_id"]]
            quote = r.get("quote") or x["text"]
            if not quote or x["text"].count(quote) != 1:
                continue
            start = x["text"].index(quote)
            refs.append(
                dict(
                    segment_id=x["id"],
                    revision=x["revision"],
                    start=start,
                    end=start + len(quote),
                    quote=quote,
                    source=x.get("source"),
                    start_ms=x.get("audio_start_ms"),
                    end_ms=x.get("audio_end_ms"),
                    relation="direct",
                    epoch=x.get("capture_epoch"),
                    disputed=False,
                )
            )
        if not refs:
            continue

        links = []
        for a in sources:
            if a.get("read_status") != "read" or not a.get("content_hash"):
                continue
            raw_url = a.get("url") or ""
            if not isinstance(raw_url, str) or _UNSAFE_URL_CHAR_RE.search(raw_url):
                continue
            url = raw_url.split("#", 1)[0]
            try:
                source_url(url)
                parts = urlsplit(url)
                if parts.scheme != "https" or parts.port not in {None, 443} or not parts.hostname:
                    continue
            except (UnicodeError, ValueError):
                continue
            date = str(a.get("retrieved_at") or "")
            if not _RETRIEVED_AT_RE.fullmatch(date):
                continue
            links.append(
                {
                    "title": a.get("title") or parts.hostname,
                    "url": url,
                    "retrieved_at": date,
                }
            )
        supported = bool(links and result.get("evidence_status") == "supported")
        fields = {
            "question": q.get("title", ""),
            "limitation": (brief.get("caveat") or "").strip()
            or (
                "仅代表所列公开来源在核验时的结果"
                if supported
                else "缺少能独立核实的公开来源；不能定案"
            ),
        }
        if links:
            fields["evidence"] = "；".join(
                x["retrieved_at"] + " " + x["url"] for x in links
            )
        rows.append(
            dict(
                id="q-" + stable([m["id"], q["id"]])[:24],
                kind="verification",
                topic=q.get("title", ""),
                text=(brief.get("short_answer") if supported else None)
                or q.get("title", "待查证"),
                roles={},
                fields=fields,
                status="stated" if supported else "disputed",
                source_refs=refs,
                verified_sources=links,
                question_version=[q.get("version"), q.get("generation")],
                emphasized=False,
                mentions=1,
            )
        )
    return sorted(rows, key=lambda x: x["id"])


def _segment_identity(s):
    return [
        s.get(k)
        for k in (
            "id",
            "revision",
            "text",
            "capture_epoch",
            "source",
            "audio_start_ms",
            "audio_end_ms",
            "transcript_disputed",
        )
    ]


def _basis_digest(source, cards):
    return stable([[_segment_identity(s) for s in source], cards])


def transcript_snapshot(wb, db, m):
    """Only original segments enter the V2 model, including disputed spans."""
    check_current(wb.store, db)
    source = final_segments(wb, db, m, include_disputed=True)
    return source, _basis_digest(source, [])


def transcript_digest(wb, db, m):
    """Check the model input without tying its lease to concurrent card updates."""
    return _snapshot_cached(wb, db, m, mode="transcript")


def _snapshot_index(source, cards):
    seg_rev = {
        s["id"]: (s.get("revision"), bool(s.get("transcript_disputed")))
        for s in source
    }
    card_ver = {c["id"]: c.get("question_version") for c in cards}
    return seg_rev, card_ver


def _snapshot_cached(wb, db, m, *, mode="full"):
    """Return a full projection, its index or digest, or just the original transcript digest."""
    check_current(wb.store, db)
    src_probe = _source_cache_probe(wb, db)
    probe = None
    if src_probe is not None:
        cache, db_path, stat_id, external_version, source_seq, entry_wv, fence_token = src_probe
        key = (
            db_path,
            stat_id,
            external_version,
            source_seq,
            m["project_id"],
            m["id"],
            _recordings_sig(m),
            fence_token,
        )
        t_bucket = "transcript_digest_src"
        s_bucket = "snapshot_src"
    else:
        probe = _cache_probe(wb, db)
        if probe is not None:
            cache, db_path, data_version, write_version, disk_sig = probe
            key = (
                db_path,
                data_version,
                write_version,
                m["project_id"],
                m["id"],
                disk_sig,
                _recordings_sig(m),
            )
            t_bucket = "transcript_digest"
            s_bucket = "snapshot"

    if src_probe is not None or probe is not None:
        if mode == "transcript":
            digest = cache.get(t_bucket, key)
            if digest is not None:
                return digest
        hit = cache.get(s_bucket, key) if mode != "transcript" else None
        if hit is not None:
            source_json, cards_json, digest, seg_rev, card_ver = hit
            if mode == "digest":
                return digest
            if mode == "index":
                return seg_rev, card_ver, digest
            return json.loads(source_json), json.loads(cards_json), digest

    def can_cache():
        if src_probe is not None:
            return _source_cache_still_valid(wb, db, db_path, stat_id, external_version, source_seq, entry_wv)
        return probe is not None and _cache_still_valid(wb, db, db_path, write_version, disk_sig)

    source = final_segments(wb, db, m, include_disputed=True)
    if mode == "transcript":
        digest = _basis_digest(source, [])
        if can_cache():
            cache.put(t_bucket, key, digest)
        return digest

    cards = verified_cards(wb, db, m, source)
    digest = _basis_digest(source, cards)
    seg_rev, card_ver = _snapshot_index(source, cards)
    if can_cache():
        entry_value = (
            json.dumps(source, ensure_ascii=False, separators=(",", ":")),
            json.dumps(cards, ensure_ascii=False, separators=(",", ":")),
            digest,
            seg_rev,
            card_ver,
        )
        cache.put(s_bucket, key, entry_value)
    if mode == "digest":
        return digest
    if mode == "index":
        return seg_rev, card_ver, digest
    return source, cards, digest


def snapshot(wb, db, m):
    return _snapshot_cached(wb, db, m, mode="full")


_DEFAULT_SNAPSHOT = snapshot


def _snapshot_index_for_query(wb, db, m):
    if snapshot is not _DEFAULT_SNAPSHOT:
        cur_segments, cur_cards, cur_digest = snapshot(wb, db, m)
        seg_rev, card_ver = _snapshot_index(cur_segments, cur_cards)
        return seg_rev, card_ver, cur_digest
    return _snapshot_cached(wb, db, m, mode="index")


def snapshot_digest(wb, db, m):
    if snapshot is not _DEFAULT_SNAPSHOT:
        return snapshot(wb, db, m)[2]
    return _snapshot_cached(wb, db, m, mode="digest")


def _source_signature(ref):
    return [
        ref.get(k)
        for k in (
            "segment_id",
            "revision",
            "start",
            "end",
            "quote",
            "relation",
            "disputed",
        )
    ]


def carry_compatible(db, m, old_run, new_run, facts):
    """Preserve an owner's correction only when source, target and scope still
    have a one-to-one match. Changed, split, merged, revoked or ambiguous
    facts never silently inherit a person's identity or deadline.
    """
    from collections import defaultdict

    def key(f):
        refs = sorted(stable(_source_signature(r)) for r in f["source_refs"])
        if f["kind"] == "verification":
            # One utterance can ground several different public questions.
            return stable([f["kind"], f["id"], f.get("question_version"), refs])
        return stable(
            [
                f["kind"],
                f.get("fields", {}).get("scope"),
                f.get("fields", {}).get("deliverable"),
                refs,
            ]
        )

    p, mid = m["project_id"], m["id"]
    before = [
        json.loads(r[0])
        for r in db.execute(
            "SELECT data FROM wb_minutes_fact WHERE project=? AND mid=? AND run=?",
            (p, mid, old_run),
        )
    ]
    left, right = defaultdict(list), defaultdict(list)
    by_id = {f["id"]: f for f in before}
    from_segment = defaultdict(set)
    for f in before:
        left[key(f)].append(f)
        for r in f["source_refs"]:
            from_segment[(f["kind"], r.get("segment_id"))].add(f["id"])
    for f in facts:
        right[key(f)].append(f)
    by_old = {}
    updates = {}
    taken = {f["id"] for f in facts}
    for evidence, items in right.items():
        prior = left.get(evidence, [])
        if len(items) == len(prior) == 1:
            f, old = items[0], prior[0]
            if f["id"] == old["id"] or old["id"] not in taken:
                for prop in (
                    "requires_rebind",
                    "possible_ancestors",
                    "ancestor_options",
                ):
                    if prop in old:
                        f[prop] = old[prop]
                by_old[old["id"]] = (old, f)
                updates[f["id"]] = old["id"]
                taken.add(old["id"])
                f["id"] = old["id"]
        for f in items:
            # Card IDs come from the original question. A moved or reissued
            # card must not inherit another question's ID, edits or aliases.
            if f["id"] in by_old or f["kind"] == "verification":
                continue
            candidates = {r["id"] for r in prior}
            if f["id"] in by_id:
                candidates.add(f["id"])
            # A changed deliverable or divided utterance can have a different ID.
            # Flag, never automatically equate, shared source and plausible scope.
            for ref in f["source_refs"]:
                for oid in from_segment[(f["kind"], ref.get("segment_id"))]:
                    old = by_id[oid]
                    if len(f["source_refs"]) == 1 or any(
                        v and v == old.get("fields", {}).get(k)
                        for k, v in f.get("fields", {}).items()
                        if k in ("scope", "deliverable")
                    ):
                        candidates.add(oid)
            if not candidates:
                continue
            f["possible_ancestors"] = sorted(candidates)
            f["ancestor_options"] = [
                {
                    "id": oid,
                    "text": by_id[oid].get("text", ""),
                    **{
                        k: by_id[oid].get("fields", {}).get(k)
                        for k in ("deliverable", "scope")
                    },
                }
                for oid in sorted(candidates)
            ]
            f["requires_rebind"] = f["kind"] == "action"
            if f["id"] in by_id:
                prior_id = f["id"]
                f["id"] = (
                    "f-"
                    + stable(
                        [
                            m["id"],
                            prior_id,
                            evidence,
                            old_run,
                            f.get("text"),
                            f.get("status"),
                        ]
                    )[:24]
                )
                updates[prior_id] = f["id"]
    for f in facts:
        for k in ("replaces", "related"):
            if f.get(k) in updates:
                f[k] = updates[f[k]]
        for k in ("action_ids", "possible_predecessors"):
            if k in f:
                f[k] = [updates.get(x, x) for x in f[k]]
    events = [
        (r[0], r[1], r[2], json.loads(r[3]))
        for r in db.execute(
            "SELECT id,event,owner,data FROM wb_minutes_edit WHERE project=? AND mid=? AND run=? ORDER BY rev,rowid",
            (p, mid, old_run),
        )
    ]
    undone = {d.get("target_event") for _, ev, _, d in events if ev == "undo"}
    old_grounded = {
        old_f["id"]: {
            "text": old_f.get("text"),
            "status": old_f.get("status"),
            "fields": dict(old_f.get("fields") or {}),
            "roles": dict(old_f.get("roles") or {}),
        }
        for old_f, _ in by_old.values()
    }
    for i, (eid, ev, owner, raw_data) in enumerate(events):
        if ev == "undo" or eid in undone or raw_data.get("fact_id") not in by_old:
            continue
        data = dict(raw_data)
        old, f = by_old[data["fact_id"]]
        field = data.get("field")
        g_old = old_grounded[old["id"]]
        if field == "speaker":
            src = old["source_refs"][data["source_index"]]
            ids = [
                j
                for j, r in enumerate(f["source_refs"])
                if _source_signature(r) == _source_signature(src)
            ]
            if len(ids) != 1:
                continue
            data["source_index"] = ids[0]
        if ev in ("choose_variant", "keep_variants"):
            choices = old.get("variants", {}).get(field) or []
            if ev == "choose_variant":
                ci = data.get("variant_index")
                if type(ci) is int and ci in range(len(choices)):
                    g_old["fields"][field] = choices[ci]["value"]
            else:
                g_old["fields"].pop(field, None)
            if old.get("variants", {}).get(field) != f.get("variants", {}).get(field):
                continue
        elif ev == "confirm" and field != "speaker" and "prior_grounded_value" not in data:
            if field in ("text", "status"):
                data["prior_grounded_value"] = g_old.get(field)
            elif field in ROLE_KEYS:
                data["prior_grounded_value"] = g_old["roles"].get(field)
            else:
                data["prior_grounded_value"] = g_old["fields"].get(field)
        cid = "c-" + stable([new_run, eid])[:32]
        data.update(key=cid, fact_id=f["id"])
        db.execute(
            "INSERT INTO wb_minutes_edit VALUES(?,?,?,?,?,?,?,?,?)",
            (
                p,
                mid,
                cid,
                owner,
                new_run,
                ev,
                -len(events) + i,
                encode(data),
                time.time(),
            ),
        )


def write_run(db, m, work, result, *, input_digest):
    from live.minutes_pipeline import catalog

    data = result["coverage"]
    expected = len(catalog(work["segments"]))
    require(
        data["expected"] == expected
        and expected > 0
        and data["extract"] == expected == data["review"],
        "纪要没有覆盖全部原话",
        409,
    )
    old = head(db, m)
    run = uuid4().hex
    rev = (old[1] if old else 0) + 1
    keys = (m["project_id"], m["id"], run)
    if old:
        carry_compatible(db, m, old[0], run, result["facts"])
    db.execute(
        "INSERT INTO wb_minutes_run VALUES(?,?,?,?,?,?)",
        (*keys, input_digest, encode(data), time.time()),
    )
    db.executemany(
        "INSERT INTO wb_minutes_fact VALUES(?,?,?,?,?,?)",
        [(*keys, f["id"], i, encode(f)) for i, f in enumerate(result["facts"])],
    )
    db.execute(
        "INSERT INTO wb_minutes_head VALUES(?,?,?,?) ON CONFLICT(project,mid) DO UPDATE SET run=excluded.run,rev=excluded.rev",
        (*keys, rev),
    )
    return rev


_SELF_ACCEPT_RE = re.compile(
    r"(?:^|[，,；;\s])(?:[^。；;！？!?「」“”\n]{0,40}?)"
    r"我(?:(?:来|会)?(?:负责|牵头|认领|跟进)|(?:来|会)(?:安排|约|组织|联系|准备|提交|交付|完成|整理|汇总|编写|给|写|处理|做|交))"
    r"[^。；;！？!?「」“”\n]{0,70}[。！!]?$"
)
_SELF_EXCLUDE_RE = re.compile(
    r"不(?:是|要|应|能|再|用|会|行|赞成|同意|负责|来)|"
    r"没(?:有|被|同意|定|法|办法|空|时间)|"
    r"别(?:让|交|给|找|再)|"
    r"有人|你(?:们|来|牵头|负责|约|去|写|做)?|他们|她们|"
    r"(?:让|叫|要|说|安排|通知|指派)我|(?:他|她)说|"
    r"如果|假如|要是|可能|或许|也许|能否|是否|建议|提议|据说|听说|待定|取消|撤销|撤回|收回承诺|作废|不算|吗|？|\?"
)


def _meeting_has_local_speakers_enabled(db, m, viewer, *, wb=None):
    """Cheap PK check: returns False only when _confirmed_segment_speakers is guaranteed empty."""
    if not viewer:
        return False
    has_records = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()
    if not has_records:
        return False
    mid, project = m["id"], m["project_id"]
    grant_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_speaker_local_grant' AND id=?",
        (mid,),
    ).fetchone()
    if grant_row:
        from live.speaker_restore_fence import speaker_state_current

        grant = json.loads(grant_row[0])
        return bool(
            wb is not None
            and speaker_state_current(wb.store, db)
            and grant.get("enabled")
            and grant.get("project_id") == project
            and grant.get("owner_id") == viewer
            and getattr(wb, "speaker_attribution", None) is not None
        )
    settings_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_voice_local_settings' AND id='default'"
    ).fetchone()
    if not settings_row or not bool(json.loads(settings_row[0]).get("enabled", False)):
        return False
    mstate_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_voice_local_meeting' AND id=?",
        (mid,),
    ).fetchone()
    if not mstate_row:
        return False
    mstate = json.loads(mstate_row[0])
    return bool(
        mstate.get("project_id") == project
        and mstate.get("owner_id") == viewer
        and mstate.get("enabled", False)
    )


def _live_speaker_segments(db, mid, ids):
    keys = sorted({mid + ":" + sid for sid in ids})
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    live = {}
    for key, raw in db.execute(
        f"SELECT id,data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
        keys,
    ):
        seg = json.loads(raw)
        sid = key[len(mid) + 1 :]
        if (
            seg.get("meeting_id") == mid
            and seg.get("id", sid) == sid
            and seg.get("segment_id", sid) == sid
            and seg.get("type") == "transcript.final"
            and not seg.get("retracted")
            and not seg.get("transcript_disputed")
        ):
            live[sid] = seg
    return live


def _confirmed_segment_speakers(db, m, viewer, facts, *, wb=None, source_cache=None):
    """Read-only projection of explicitly confirmed segment speakers for this meeting.

    Strictly enforces:
    - segment is live transcript.final (never transcript.retracted, retracted, disputed, or stale revision)
    - wb_speaker_local_* requires SpeakerRestoreFence + enabled grant + full acoustic basis check
      and never falls through on revoked attribution grants
    - wb_voice_local_meeting requires enabled global settings + enabled meeting state +
      SpeakerLocalService._reconcile_segment_basis(basis + acoustic_revision) + non-forgotten profile
    """
    if not viewer:
        return {}
    needed = {
        (r["segment_id"], r["revision"])
        for f in facts
        for r in f.get("source_refs", [])
        if r.get("segment_id") and r.get("revision") is not None and not r.get("disputed")
    }
    if not needed:
        return {}
    mid, project = m["id"], m["project_id"]
    has_records = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()
    if not has_records:
        return {}
    live_segments = _live_speaker_segments(db, mid, (sid for sid, _ in needed))
    if source_cache is not None:
        source_cache.update(live_segments)
    valid = {
        (sid, rev)
        for sid, rev in needed
        if (seg := live_segments.get(sid)) is not None
        and seg.get("revision") == rev
    }
    if not valid:
        return {}

    resolved = {}
    # Source 1: speaker_attribution (wb_speaker_local_grant + wb_speaker_local_label)
    grant_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_speaker_local_grant' AND id=?",
        (mid,),
    ).fetchone()
    if grant_row:
        from live.speaker_restore_fence import speaker_state_current

        grant = json.loads(grant_row[0])
        fence_ok = wb is not None and speaker_state_current(wb.store, db)
        grant_ok = (
            fence_ok
            and bool(grant.get("enabled"))
            and grant.get("project_id") == project
            and grant.get("owner_id") == viewer
        )
        if grant_ok:
            attribution = getattr(wb, "speaker_attribution", None)
            if attribution is not None:
                from live.speaker_attribution import AttributionReference

                refs = [
                    AttributionReference(segment_id=sid, revision=rev)
                    for sid, rev in sorted(valid)
                ]
                reviewed = attribution._review_in(
                    db, {"id": viewer, "project_id": project}, m, grant, refs
                )
                for item in reviewed.get("items", []):
                    name = item.get("display_name")
                    if (
                        item.get("state") == "confirmed"
                        and isinstance(name, str)
                        and name.strip()
                    ):
                        resolved[(item["segment_id"], item["revision"])] = name.strip()
        # A meeting governed by speaker_attribution must never fall through to
        # wb_voice_local_meeting when its attribution grant/fence is revoked.
        return resolved

    # Source 2: SpeakerLocal (wb_voice_local_settings + wb_voice_local_meeting)
    settings_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_voice_local_settings' AND id='default'"
    ).fetchone()
    if not settings_row or not bool(json.loads(settings_row[0]).get("enabled", False)):
        return resolved
    mstate_row = db.execute(
        "SELECT data FROM records WHERE kind='wb_voice_local_meeting' AND id=?",
        (mid,),
    ).fetchone()
    if not mstate_row:
        return resolved
    mstate = json.loads(mstate_row[0])
    if (
        mstate.get("project_id") != project
        or mstate.get("owner_id") != viewer
        or not bool(mstate.get("enabled", False))
    ):
        return resolved

    from live.speaker_local import SpeakerLocalService

    reconciled = {
        "segments": dict(mstate.get("segments") or {}),
        "confirmed_segments": dict(mstate.get("confirmed_segments") or {}),
        "segment_overrides": dict(mstate.get("segment_overrides") or {}),
        "legacy_review_segments": dict(mstate.get("legacy_review_segments") or {}),
        "legacy_review_groups": dict(mstate.get("legacy_review_groups") or {}),
        "group_suggestions": dict(mstate.get("group_suggestions") or {}),
        "group_labels": dict(mstate.get("group_labels") or {}),
        "history": [],
    }
    SpeakerLocalService._reconcile_segment_basis(reconciled, live_segments)
    overrides = reconciled["segment_overrides"]
    confirmed = reconciled["confirmed_segments"]

    profiles = {}
    for pid, raw in db.execute(
        "SELECT id,data FROM records WHERE kind='wb_voice_local_profile' "
        "AND json_extract(data,'$.project_id')=?",
        (project,),
    ):
        prof = json.loads(raw)
        if prof.get("owner_id") == viewer and prof.get("state") != "forgotten":
            profiles[pid] = prof

    for sid, rev in valid:
        ov = overrides.get(sid) or {}
        if ov.get("cleared"):
            continue
        entry = ov if ov.get("display_name") else (confirmed.get(sid) or {})
        raw_name = entry.get("display_name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        pid = entry.get("profile_id")
        if pid:
            prof = profiles.get(pid)
            if not prof or not isinstance(prof.get("display_name"), str) or not prof["display_name"].strip():
                # Forgotten or unavailable profile must not project stale display names.
                continue
            resolved[(sid, rev)] = prof["display_name"].strip()
        else:
            resolved[(sid, rev)] = raw_name.strip()
    return resolved


_DEFAULT_CONFIRMED_SEGMENT_SPEAKERS = _confirmed_segment_speakers


def _self_acceptance_matches(fact, ref):
    if (
        not ref.get("confirmed_speaker")
        or ref.get("disputed")
        or ref.get("relation") != "direct"
        or fact.get("status", "stated") not in {"stated", "assigned", "accepted"}
        or (fact.get("fields") or {}).get("condition")
    ):
        return False
    quote = ref.get("quote") or ""
    if not _SELF_ACCEPT_RE.search(quote) or _SELF_EXCLUDE_RE.search(quote):
        return False
    fields = fact.get("fields") or {}
    deliverable = fields.get("deliverable")
    if not deliverable:
        return True
    anchors = [
        v
        for k in ("deliverable", "subject", "scope")
        if isinstance(v := fields.get(k), str) and v
    ]
    if any(anchor in quote for anchor in anchors):
        return True
    stripped = re.sub(r"[\s，,。！!；;]", "", quote)
    return len(stripped) <= 12


_SENTENCE_STOPS = "。！？!?；;\n"
_SENTENCE_END = re.compile(f"[{_SENTENCE_STOPS}]")


def _acceptance_context_matches(ref, source):
    """Check the bound occurrence in its full sentence, without expanding the shared quote."""
    if not source or type(ref.get("revision")) is not int or source.get("revision") != ref["revision"]:
        return False
    text = source.get("text") or ""
    if "start" not in ref and "end" not in ref:
        # Older confirmations without offsets can only identify an entire utterance.
        return text == ref["quote"]
    start, end = ref.get("start"), ref.get("end")
    if not (type(start) is int and type(end) is int and 0 <= start < end <= len(text)):
        return False
    if text[start:end] != ref["quote"]:
        return False
    left = max(text.rfind(stop, 0, start) for stop in _SENTENCE_STOPS) + 1
    stop = _SENTENCE_END.search(text, end - 1)
    sentence = text[left : stop.end() if stop else len(text)].rstrip("；;\n")
    return bool(_SELF_ACCEPT_RE.search(sentence) and not _SELF_EXCLUDE_RE.search(sentence))


def _apply_self_acceptance(db, mid, facts, is_ref_current, sources):
    # Recompute from the final non-undone speaker confirmations, rather than
    # inheriting an earlier identity after the same source was corrected.
    pending = []
    for f in facts:
        if f["kind"] != "action" or "accepted" in f["roles"]:
            continue
        candidates = [
            r
            for r in f["source_refs"]
            if is_ref_current(r) and _self_acceptance_matches(f, r)
        ]
        if candidates:
            pending.append((f, candidates))
    if not pending:
        return
    # The local attribution pass usually loaded these rows already. Manual edits
    # in the shared view only need the remaining candidate source ids.
    # Standalone minutes without a transcript store have only their literal
    # quotes. A live workbench must never fall back to an unbound quotation.
    has_store = bool(sources) or db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()
    if has_store:
        needed = {r["segment_id"] for _, refs in pending for r in refs if r.get("segment_id")}
        sources.update(_live_speaker_segments(db, mid, needed - sources.keys()))
    for f, candidates in pending:
        qualified = [
            ref for ref in candidates
            if (not has_store and "segment_id" not in ref)
            or _acceptance_context_matches(ref, sources.get(ref.get("segment_id")))
        ]
        speakers = {r["confirmed_speaker"] for r in qualified}
        if len(speakers) == 1:
            f["roles"]["accepted"] = speakers.pop()
            f.setdefault("field_sources", {})["accepted"] = qualified


def apply_events(
    db,
    m,
    run,
    facts,
    viewer,
    *,
    wb=None,
    include_local_speakers=True,
    is_ref_current=None,
    _return_dual=False,
):
    if is_ref_current is None:
        is_ref_current = lambda _ref: True
    by_id = {f["id"]: f for f in facts}
    grounded = {
        f["id"]: {
            "text": f.get("text"),
            "status": f.get("status"),
            "fields": dict(f.get("fields") or {}),
            "roles": dict(f.get("roles") or {}),
            "field_sources": {
                k: list(v) if isinstance(v, list) else []
                for k, v in (f.get("field_sources") or {}).items()
            },
            "source_refs": list(f.get("source_refs") or []),
        }
        for f in facts
    }
    history = []
    for row in db.execute(
        "SELECT id,event,owner,data FROM wb_minutes_edit WHERE project=? AND mid=? AND run=? ORDER BY rev",
        (m["project_id"], m["id"], run),
    ):
        history.append((row[0], row[1], row[2], json.loads(row[3])))
    undone = {
        data.get("target_event") for _, action, _, data in history if action == "undo"
    }
    explicit_speaker_edits = set()
    for key, action, owner, data in history:
        if key in undone or action == "undo":
            continue
        f = by_id.get(data["fact_id"])
        if not f:
            continue
        fid = f["id"]
        g_base = grounded[fid]
        field, value = data["field"], data.get("value")
        if action == "rebind_task":
            if f.get("requires_rebind") and (
                value == "new" or value in f.get("possible_ancestors", [])
            ):
                f["requires_rebind"] = False
                if value != "new":
                    f["task_anchor_fid"] = value
                f.setdefault("revisions", []).append(
                    {"id": key, "field": field, "source": "会后确认"}
                )
            continue
        if action in ("choose_variant", "keep_variants"):
            choices = f.get("variants", {}).get(field) or []
            if not choices:
                continue
            if action == "choose_variant":
                ci = data.get("variant_index")
                if type(ci) is not int or ci not in range(len(choices)):
                    continue
                chosen_val = choices[ci]["value"]
                chosen_refs = list(choices[ci]["source_refs"])
                f["fields"][field] = chosen_val
                f.setdefault("field_sources", {})[field] = chosen_refs
                g_base["fields"][field] = chosen_val
                g_base["field_sources"][field] = chosen_refs
            else:
                f["fields"].pop(field, None)
                f.get("field_sources", {}).pop(field, None)
                g_base["fields"].pop(field, None)
                g_base["field_sources"].pop(field, None)
            if "field_revisions" in f:
                f["field_revisions"].pop(field, None)
                if not f["field_revisions"]:
                    f.pop("field_revisions", None)
            f.setdefault("variant_decisions", {})[field] = action
            f.setdefault("revisions", []).append(
                {"id": key, "field": field, "source": "会后确认"}
            )
            continue
        if field == "speaker":
            # Scope the correction to the original attributed span. Do not
            # rename a person globally, or turn “你牵头” into my own assignment.
            idx = data.get("source_index")
            if type(idx) is not int or not 0 <= idx < len(f["source_refs"]):
                continue
            ref = f["source_refs"][idx]
            if not is_ref_current(ref):
                continue
            if value == "本人" and owner != viewer:
                continue
            ref["confirmed_speaker"] = value
            explicit_speaker_edits.add((fid, idx))
            f.setdefault("revisions", []).append(
                {"id": key, "field": field, "source": "会后确认"}
            )
            continue
        if field in ROLE_KEYS:
            if value == "本人" and owner != viewer:
                f["roles"].pop(field, None)
                if "field_revisions" in f:
                    f["field_revisions"].pop(field, None)
                    if not f["field_revisions"]:
                        f.pop("field_revisions", None)
                continue
            if value == "":
                f["roles"].pop(field, None)
            else:
                f["roles"][field] = value
            current_val = f["roles"].get(field)
            default_base = g_base["roles"].get(field)
        elif field in ("text", "status"):
            f[field] = value
            current_val = f.get(field)
            default_base = g_base.get(field)
        else:
            f["fields"][field] = value
            current_val = f["fields"].get(field)
            default_base = g_base["fields"].get(field)
        base_val = (
            data["prior_grounded_value"]
            if "prior_grounded_value" in data
            else default_base
        )
        if field in ROLE_KEYS and base_val == "本人" and owner != viewer:
            base_val = None
        if current_val != base_val:
            orig_refs = list(
                g_base["field_sources"].get(field)
                or (g_base["source_refs"] if field in ("text", "status") else [])
            )
            f.setdefault("field_revisions", {})[field] = {
                "event_id": key,
                "field": field,
                "original_value": base_val,
                "revised_value": current_val,
                "source": "post_meeting_revision",
                "source_label": "会后修订",
                "original_source_refs": orig_refs,
            }
        elif "field_revisions" in f:
            f["field_revisions"].pop(field, None)
            if not f["field_revisions"]:
                f.pop("field_revisions", None)
        f.setdefault("revisions", []).append(
            {"id": key, "field": field, "source": "会后确认"}
        )
    # Project confirmed per-segment speaker identities from transcript attribution
    # into owner-local views without explicit minutes overrides (never into shared 03).
    sources = {}
    confirmed_speakers = (
        _confirmed_segment_speakers(db, m, viewer, facts, wb=wb, source_cache=sources)
        if include_local_speakers
        else {}
    )
    facts_without_local = None
    if confirmed_speakers:
        targets = []
        for f_idx, f in enumerate(facts):
            for idx, ref in enumerate(f.get("source_refs", [])):
                if (
                    (f["id"], idx) in explicit_speaker_edits
                    or ref.get("confirmed_speaker")
                    or not is_ref_current(ref)
                ):
                    continue
                key = (ref.get("segment_id"), ref.get("revision"))
                if key in confirmed_speakers:
                    targets.append((f_idx, idx, confirmed_speakers[key]))
        if targets:
            if _return_dual:
                facts_without_local = copy.deepcopy(facts)
            for f_idx, idx, speaker_name in targets:
                ref = facts[f_idx]["source_refs"][idx]
                ref["confirmed_speaker"] = speaker_name
                ref["speaker_source"] = "transcript_confirmed"
    _apply_self_acceptance(db, m["id"], chain(facts, facts_without_local or ()), is_ref_current, sources)
    if _return_dual:
        return facts, facts_without_local
    return facts


def _projection_base(m):
    from live.transcript_reading_archive import _coverage_incomplete

    state = m.get("summary", {}).get("state", "local_only")
    return {
        "enabled": True,
        "complete": False,
        "basis_stale": False,
        "basis_digest": "",
        "state": state,
        "transcript_gaps": bool(_coverage_incomplete(m)),
        "generation_issue": {
            k: v
            for k, v in (m.get("summary", {}).get("error_details") or {}).items()
            if k in ("code", "phase", "first_span", "last_span", "message",
                     "group_ix", "error_code", "correction_attempts")
            and (m.get("summary", {}).get("error_details") or {}).get("code")
            in (
                "minutes_incomplete_slice",
                "minutes_context_limit",
                "minutes_cost_paused",
                "minutes_scan_limit",
                "minutes_call_limit_insufficient",
                "minutes_handshake_not_sent",
            )
        },
        "file_state": (m.get("base_files", {}).get("minutes_v2") or {}).get(
            "state", "not_written"
        ),
        "title": m["title"],
        "run": None,
        "revision": 0,
        "coverage": {},
        "sections": {s: [] for s in SECTIONS},
        "meeting_id": m["id"],
    }


def _finalize_projection_from_facts(
    m, h, item, seg_rev_map, card_ver_map, cur_digest, fs, _ref_is_current
):
    result = _projection_base(m)
    state = result["state"]
    run, rev = h
    basis_stale = cur_digest != item[0]
    result.update(
        run=run,
        revision=rev,
        coverage=json.loads(item[1]),
        basis_stale=basis_stale,
        basis_digest=cur_digest[:16],
    )
    if basis_stale and state not in {"pending", "running", "outcome_unknown", "failed", "cancelled"}:
        result["state"] = "stale"

    stale_transcript_facts = 0
    stale_verification_cards = 0
    for fact in fs:
        if fact["kind"] == "verification":
            fact_stale = card_ver_map.get(fact["id"]) != fact.get(
                "question_version"
            ) or any(
                not _ref_is_current(r) for r in (fact.get("source_refs") or ())
            )
            if fact_stale:
                stale_verification_cards += 1
        else:
            all_refs = list(fact.get("source_refs") or ())
            for ref_list in (fact.get("field_sources") or {}).values():
                if isinstance(ref_list, list):
                    all_refs.extend(ref_list)
            all_refs.extend(fact.get("mention_sources") or ())
            for choices in (fact.get("variants") or {}).values():
                if isinstance(choices, list):
                    for choice in choices:
                        if isinstance(choice, dict):
                            all_refs.extend(choice.get("source_refs") or ())
            fact_stale = any(not _ref_is_current(r) for r in all_refs)
            if fact_stale:
                stale_transcript_facts += 1
        fact["basis_stale"] = fact_stale
        # An uncertain conclusion must not turn into a confident short title.
        status = fact["status"]
        revs = fact.get("field_revisions") or {}
        has_compact_rev = "text" in revs or "status" in revs
        pieces = [fact["text"]]
        for k in ("polarity", "scope", "quantity", "condition", "due", "exclusion"):
            val = fact.get("fields", {}).get(k)
            if val and val not in "".join(pieces):
                pieces.append(FIELD_LABELS[k] + "：" + val)
                if k in revs:
                    has_compact_rev = True
            elif val and k in revs:
                has_compact_rev = True
        if status not in ("stated",) and STATUSES.get(status):
            pieces.append(STATUSES[status])
        if fact.get("variants") and not all(
            fact.get("variant_decisions", {}).get(k) == "choose_variant"
            for k in fact["variants"]
        ):
            pieces.append("存在待核分歧")
        if has_compact_rev:
            pieces.append("含会后修订")
        candidate = "；".join(pieces)
        if width(candidate) <= 90:
            fact["display_text"] = candidate
    sections = result["sections"]
    for f in fs:
        sections[SECTION_KIND[f["kind"]]].append(f)
    ranked = sorted(
        (f for f in fs if f["status"] not in {"superseded", "cancelled"}), key=priority
    )
    sections["focus"] = [f for f in ranked if f["emphasized"]]
    sections["overview"] = sections["focus"] or [
        f for f in ranked if f["kind"] in {"decision", "discussion", "need"}
    ]
    sections["personal"] = [
        f for f in sections["actions"] if matches_filter(f, "mine", None)
    ]
    unique = {}
    for f in fs:
        for r in f["source_refs"]:
            key = stable([r["segment_id"], r["revision"], r["start"], r["end"]])
            unique.setdefault(
                key,
                {
                    "id": "s-" + key[:24],
                    "kind": "source",
                    "text": r["quote"],
                    "fields": {},
                    "source_refs": [r],
                    "roles": {},
                    "status": "stated",
                },
            )
    sections["sources"] = list(unique.values())
    result.update(
        complete=not basis_stale,
        stale_summary=(
            {
                "transcript_facts": stale_transcript_facts,
                "verification_cards": stale_verification_cards,
            }
            if basis_stale
            else None
        ),
    )
    return result, cur_digest


def _is_source_ref_current(seg_rev_map, ref):
    if not isinstance(ref, dict):
        return False
    seg = seg_rev_map.get(ref.get("segment_id"))
    return bool(
        seg is not None
        and seg[0] == ref.get("revision")
        and seg[1] == bool(ref.get("disputed"))
    )


def _build_projection_from_parts(
    wb,
    db,
    m,
    viewer,
    *,
    h,
    item,
    seg_rev_map,
    card_ver_map,
    cur_digest,
    raw_facts,
    allow_edits=True,
    include_local_speakers=True,
    _return_dual=False,
):
    run, _rev = h

    def _ref_is_current(ref):
        return _is_source_ref_current(seg_rev_map, ref)

    fs = [json.loads(raw) for raw in raw_facts]
    fs_without_local = None
    if allow_edits:
        if _return_dual and include_local_speakers:
            fs, fs_without_local = apply_events(
                db,
                m,
                run,
                fs,
                viewer,
                wb=wb,
                include_local_speakers=True,
                is_ref_current=_ref_is_current,
                _return_dual=True,
            )
        else:
            apply_events(
                db,
                m,
                run,
                fs,
                viewer,
                wb=wb,
                include_local_speakers=include_local_speakers,
                is_ref_current=_ref_is_current,
            )

    result, cur_digest = _finalize_projection_from_facts(
        m, h, item, seg_rev_map, card_ver_map, cur_digest, fs, _ref_is_current
    )
    if _return_dual:
        alt_false = (
            _finalize_projection_from_facts(
                m, h, item, seg_rev_map, card_ver_map, cur_digest, fs_without_local, _ref_is_current
            )[0]
            if fs_without_local is not None
            else None
        )
        return result, cur_digest, alt_false
    return result, cur_digest


def _compute_projection_core(
    wb, db, m, viewer, h, *, allow_edits, include_local_speakers, want_dual=False
):
    if not h:
        from live.minutes_pipeline import catalog, batches

        result = _projection_base(m)
        if m["state"] == "ended":
            raw = final_segments(wb, db, m, include_disputed=True)
            spans = catalog(raw)
            minimum = 2 * len(list(batches(spans)))
            result["coverage"] = {
                "segments": len(raw),
                "expected": len(spans),
                "minimum_scan_calls": minimum,
                "model_call_limit": wb.capabilities.get("model_request_limit"),
                # Commercial terms belong to the owner's /minutes/budget
                # endpoint, never to shared minutes or vault projections.
                "estimate_basis": "per_meeting_budget",
                "complete": False,
            }
        return result, "", None, True, None

    run, _rev = h
    p = m["project_id"]
    mid = m["id"]
    item = db.execute(
        "SELECT input,coverage FROM wb_minutes_run WHERE project=? AND mid=? AND run=?",
        (p, mid, run),
    ).fetchone()
    if not item:
        return _projection_base(m), "", None, True, None

    seg_rev_map, card_ver_map, cur_digest = _snapshot_index_for_query(wb, db, m)
    raw_facts = [
        r[0]
        for r in db.execute(
            "SELECT data FROM wb_minutes_fact WHERE project=? AND mid=? AND run=? ORDER BY ord",
            (p, mid, run),
        )
    ]
    parts = (h, item, seg_rev_map, card_ver_map, cur_digest, raw_facts)
    if want_dual and include_local_speakers and allow_edits:
        result, cur_digest, alt_false = _build_projection_from_parts(
            wb,
            db,
            m,
            viewer,
            h=h,
            item=item,
            seg_rev_map=seg_rev_map,
            card_ver_map=card_ver_map,
            cur_digest=cur_digest,
            raw_facts=raw_facts,
            allow_edits=True,
            include_local_speakers=True,
            _return_dual=True,
        )
        return result, cur_digest, alt_false, (alt_false is None), parts

    result, cur_digest = _build_projection_from_parts(
        wb,
        db,
        m,
        viewer,
        h=h,
        item=item,
        seg_rev_map=seg_rev_map,
        card_ver_map=card_ver_map,
        cur_digest=cur_digest,
        raw_facts=raw_facts,
        allow_edits=allow_edits,
        include_local_speakers=include_local_speakers,
    )
    return result, cur_digest, None, (not allow_edits), parts


def make_projection(
    wb, db, m, viewer, *, allow_edits=True, include_local_speakers=True, return_digest=False
):
    from live.transcript_reading_archive import _coverage_incomplete

    # Always enforce the restore fence before reading or populating any cache.
    check_current(wb.store, db)
    h = head(db, m)
    head_run, head_rev = (h[0], h[1]) if h else (None, 0)
    speaker_state = _speaker_projection_state(wb, db)
    probe = None if snapshot is not _DEFAULT_SNAPSHOT else _cache_probe(wb, db)
    want_local = bool(include_local_speakers)
    allow_edits_bool = bool(allow_edits)
    base_key = None
    cache_key = None
    if probe is not None:
        cache, db_path, data_version, write_version, disk_sig = probe
        summary = m.get("summary") or {}
        meta_sig = (
            m["title"],
            m["state"],
            summary.get("state", "local_only"),
            encode(summary.get("error_details")) if summary.get("error_details") else "",
            (m.get("base_files", {}).get("minutes_v2") or {}).get("state", "not_written"),
            bool(_coverage_incomplete(m)),
            wb.capabilities.get("model_request_limit") if not h else None,
            _recordings_sig(m),
        )
        base_key = (
            db_path,
            data_version,
            write_version,
            m["project_id"],
            m["id"],
            head_run,
            head_rev,
            viewer,
            allow_edits_bool,
            speaker_state,
            disk_sig,
            meta_sig,
        )
        cache_key = (base_key, want_local)
        hit = cache.get("projection", cache_key)
        if hit is not None:
            result_json, cur_digest = hit
            obj = json.loads(result_json)
            return (obj, cur_digest) if return_digest else obj
        if (
            want_local
            and _confirmed_segment_speakers is _DEFAULT_CONFIRMED_SEGMENT_SPEAKERS
            and (alt_hit := cache.get("projection", (base_key, False))) is not None
            and not _meeting_has_local_speakers_enabled(db, m, viewer, wb=wb)
        ):
            result_json, cur_digest = alt_hit
            cache.put("projection", cache_key, alt_hit)
            obj = json.loads(result_json)
            return (obj, cur_digest) if return_digest else obj

        # Per-meeting singleflight on base_key so concurrent /minutes (True) and
        # /files/summary (False) share the projection build without duplicating work.
        with cache._inflight_lock:
            hit = cache.get("projection", cache_key)
            if hit is not None:
                result_json, cur_digest = hit
                obj = json.loads(result_json)
                return (obj, cur_digest) if return_digest else obj
            flight = cache._inflight.get(base_key)
            if flight is None:
                flight = _ProjectionFlight(want_local)
                cache._inflight[base_key] = flight
                is_leader = True
            else:
                is_leader = False

        if not is_leader:
            flight.event.wait()
            if flight.error is not None:
                if want_local or not flight.leader_local or not isinstance(flight.error, Exception):
                    raise flight.error
                # An owner-only speaker lookup can fail even when the shared
                # document is intact. Rebuild on the waiter's checked snapshot.
                check_current(wb.store, db)
            if flight.cacheable and want_local in flight.results:
                result_json, cur_digest = flight.results[want_local]
                obj = json.loads(result_json)
                return (obj, cur_digest) if return_digest else obj
            if (
                flight.cacheable
                and want_local
                and False in flight.results
                and _confirmed_segment_speakers is _DEFAULT_CONFIRMED_SEGMENT_SPEAKERS
                and not _meeting_has_local_speakers_enabled(db, m, viewer, wb=wb)
            ):
                result_json, cur_digest = flight.results[False]
                if _cache_still_valid(wb, db, db_path, write_version, disk_sig):
                    cache.put("projection", (base_key, True), (result_json, cur_digest))
                obj = json.loads(result_json)
                return (obj, cur_digest) if return_digest else obj
            if flight.cacheable and want_local and flight.parts is not None:
                # Leader built False; reuse loaded DB parts without re-scanning segments/facts.
                p_h, p_item, seg_rev_map, card_ver_map, cur_digest, raw_facts = flight.parts
                result, cur_digest, alt_false = _build_projection_from_parts(
                    wb,
                    db,
                    m,
                    viewer,
                    h=p_h,
                    item=p_item,
                    seg_rev_map=seg_rev_map,
                    card_ver_map=card_ver_map,
                    cur_digest=cur_digest,
                    raw_facts=raw_facts,
                    allow_edits=allow_edits_bool,
                    include_local_speakers=True,
                    _return_dual=allow_edits_bool,
                )
                if _cache_still_valid(wb, db, db_path, write_version, disk_sig):
                    result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                    cache.put("projection", (base_key, True), (result_json, cur_digest))
                    if alt_false is None:
                        cache.put("projection", (base_key, False), (result_json, cur_digest))
                return (result, cur_digest) if return_digest else result
            # The leader's snapshot or its local overlay could not be reused.
            result, cur_digest, _, _, _ = _compute_projection_core(
                wb, db, m, viewer, h,
                allow_edits=allow_edits_bool,
                include_local_speakers=want_local,
                want_dual=False,
            )
            return (result, cur_digest) if return_digest else result

        try:
            result, cur_digest, alt_false, alt_identical, parts = _compute_projection_core(
                wb,
                db,
                m,
                viewer,
                h,
                allow_edits=allow_edits_bool,
                include_local_speakers=want_local,
                want_dual=want_local and allow_edits_bool,
            )
            if _cache_still_valid(wb, db, db_path, write_version, disk_sig):
                result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                cache.put("projection", (base_key, want_local), (result_json, cur_digest))
                flight.results[want_local] = (result_json, cur_digest)
                if alt_identical:
                    cache.put("projection", (base_key, not want_local), (result_json, cur_digest))
                    flight.results[not want_local] = (result_json, cur_digest)
                elif want_local and alt_false is not None:
                    false_json = json.dumps(alt_false, ensure_ascii=False, separators=(",", ":"))
                    cache.put("projection", (base_key, False), (false_json, cur_digest))
                    flight.results[False] = (false_json, cur_digest)
                flight.parts = parts
                flight.cacheable = True
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with cache._inflight_lock:
                cache._inflight.pop(base_key, None)
            flight.event.set()
        return (result, cur_digest) if return_digest else result

    result, cur_digest, _, _, _ = _compute_projection_core(
        wb, db, m, viewer, h,
        allow_edits=allow_edits_bool,
        include_local_speakers=want_local,
        want_dual=False,
    )
    return (result, cur_digest) if return_digest else result


def matches_filter(f, which, role):
    roles = f["roles"]
    if which == "all" and not role:
        return True
    if role and (not roles.get(role) or (which == "mine" and roles[role] != "本人")):
        return False
    if which == "history":
        return not active_status(f) or bool(f.get("basis_stale"))
    if f.get("basis_stale"):
        return False
    if which == "all":
        return True
    if not active_status(f):
        return False
    if which == "mine":
        if f["status"] == "disputed":
            return False
        return any(
            roles.get(k) == "本人" for k in ("assigned", "accepted", "lead", "assist")
        )
    if which == "initiated":
        return roles.get("initiated") == "本人"
    if which == "team":
        return bool(roles.get("team"))
    if which == "pending_review":
        return not any(roles.get(k) for k in ("assigned", "accepted", "lead", "team"))
    return False


def notify_vault(wb, principal, mid, event):
    if not principal or not hasattr(wb, "obsidian"):
        return
    try:
        getattr(wb.obsidian, event)(principal, mid)
    except Exception:
        # Primary commit succeeded. Never schedule another paid model request
        # because an optional local archive could not be refreshed.
        logging.getLogger(__name__).warning(
            "Optional local vault update unavailable (%s)", event
        )


_PRIVATE_CONTINUITY_KEYS = frozenset({
    "private_continuity_delta",
    "private_delta",
    "pre_meeting_summary",
    "active_reminders",
    "continuity",
})


def strip_private_continuity(payload):
    """Recursively strip private cross-meeting continuity data across nested dicts and lists/tuples."""
    if isinstance(payload, dict):
        out = {}
        changed = False
        for k, v in payload.items():
            if k in _PRIVATE_CONTINUITY_KEYS:
                changed = True
                continue
            nv = strip_private_continuity(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else payload
    if isinstance(payload, list):
        changed = False
        out_list = []
        for item in payload:
            ni = strip_private_continuity(item)
            if ni is not item:
                changed = True
            out_list.append(ni)
        return out_list if changed else payload
    if isinstance(payload, tuple):
        changed = False
        out_items = []
        for item in payload:
            ni = strip_private_continuity(item)
            if ni is not item:
                changed = True
            out_items.append(ni)
        return tuple(out_items) if changed else payload
    return payload


def render(projection):
    from live.obsidian_render import text as literal

    projection = strip_private_continuity(projection)
    text = [
        f"# {literal(projection['title'])} · 会议纪要",
        "",
        f"> 事实修订 {projection['revision']}。不含私人手记。",
        *(
            ["> 原话或查证依据已更新；本文件展示上一版已核对纪要，重生成前不会覆盖。"]
            if projection.get("basis_stale")
            else []
        ),
        *(
            ["> 转写或录音存在缺口；本文件仅涵盖已保存的原话。"]
            if projection.get("transcript_gaps")
            else []
        ),
        "",
    ]
    text.extend(["> 本页为摘要，完整讨论和修订记录见 Vera 的「全部事实」。", ""])
    sections = reading_sections(projection["sections"])
    order = ["focus", "metrics", "decisions", "actions", "questions"]
    for sec in order + [k for k in LABELS if k not in order]:
        rows = sections.get(sec, [])
        if not rows:
            continue
        if sec == "metrics":
            data = [(row, metric_cells(row)) for row in rows]
            compare = any(values[1] != "—" for _, values in data)
            text.extend(["## 关键数据", ""])
            text.extend(["| 指标 | 原值 | 记录值 | 变化 | 原话 |", "| --- | ---: | ---: | ---: | --- |"]
                        if compare else ["| 指标 | 记录值 | 原话 |", "| --- | ---: | --- |"])
            for row, values in data:
                cells = [literal(x) for x in (values if compare else values[::2])]
                times = [r["start_ms"] for r in row.get("source_refs", []) if r.get("start_ms") is not None]
                seconds = int(times[0] // 1000) if times else 0
                cells.append(f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}" if times else "—")
                text.append("| " + " | ".join(cells) + " |")
            text.append("")
            continue
        label = "待确认" if sec == "questions" else LABELS[sec]
        text.extend(["## " + label, ""])
        for index, row in enumerate(rows):
            if sec == "questions" and index == 6:
                text.append("")
                fold_start = len(text)
            field_revs = row.get("field_revisions") or {}
            text.append("- " + literal(row["text"]))
            if t_rev := field_revs.get("text"):
                orig_text = t_rev.get("original_value")
                text.append(
                    f"  - 表述来源：会后修订（原表述：{literal(orig_text)}）"
                    if orig_text
                    else "  - 表述来源：会后修订"
                )
            extra = {**row.get("fields", {}), **row.get("roles", {})}
            if sec in ("actions", "questions"):
                status_label = STATUSES.get(row.get("status"), "待核实")
                if sec == "questions" and status_label != "待核实":
                    status_label = "待核实（" + status_label + "）"
                if s_rev := field_revs.get("status"):
                    orig_status = s_rev.get("original_value")
                    status_suffix = (
                        f"（原值：{STATUSES.get(orig_status, literal(orig_status))}；来源：会后修订）"
                        if orig_status
                        else "（来源：会后修订）"
                    )
                    text.append("  - 状态：" + status_label + status_suffix)
                else:
                    text.append("  - 状态：" + status_label)
                if (sec == "actions" or row.get("kind") == "action") and not any(
                    extra.get(k) and extra[k] != "本人" for k in ("lead", "assigned", "accepted", "team")
                ):
                    text.append("  - 负责人待确认")
            for k, v in extra.items():
                if k in ROLE_KEYS and v == "本人":
                    continue  # A shareable file is not the owner's private role view.
                item_line = "  - " + FIELD_LABELS.get(k, "核对信息") + "：" + literal(v)
                if rev_info := field_revs.get(k):
                    orig_val = rev_info.get("original_value")
                    if orig_val and not (k in ROLE_KEYS and orig_val == "本人"):
                        item_line += f"（原值：{literal(orig_val)}；来源：会后修订）"
                    else:
                        item_line += "（来源：会后修订）"
                text.append(item_line)
            for field, choices in row.get("variants", {}).items():
                if row.get("variant_decisions", {}).get(field) != "choose_variant":
                    text.append(
                        "  - "
                        + FIELD_LABELS.get(field, "字段")
                        + "存在分歧："
                        + " / ".join(literal(v["value"]) for v in choices)
                    )
            locations = []
            for ref in row.get("source_refs", []):
                if ref.get("start_ms") is not None:
                    seconds = int(ref["start_ms"] // 1000)
                    locations.append(f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")
            if locations:
                text.append("  - 原话 " + "、".join(dict.fromkeys(locations)))
        if sec == "questions" and len(rows) > 6:
            fold_pending(text, fold_start, len(rows) - 6)
        text.append("")
    return "\n".join(text)


def read_draft(wb, db, m, owner):
    check_current(wb.store, db)
    row = db.execute(
        "SELECT rev,input,body,manual,suggestion,suggestion_input FROM wb_minutes_draft "
        "WHERE project=? AND mid=? AND owner=?", (m["project_id"], m["id"], document_owner(m, owner)),
    ).fetchone()
    if not row:
        return None
    current = transcript_digest(wb, db, m)
    return {"revision": row[0], "stale": current != row[1], "markdown": row[2],
            "manual": bool(row[3]), "suggestion": row[4] if row[5] == current else None}


def draft_file(wb, db, m, owner):
    if m.get("display_shared") and m.get("private_draft"):
        raise LiveError("本次授权的纪要仅限个人视图。", 403)
    draft = read_draft(wb, db, m, owner)
    return document_file(wb, db, m, draft) if draft else None


def _review_archive(wb, db, meeting, projection):
    # Only older meetings without an owner document use the reviewed reading
    # as their archive. Running a check is never a second document publish.
    if has_document(db, meeting):
        return {"state": "local_only"}
    return wb._archive_file(db, meeting, "minutes_v2", render(projection), "03-会议纪要-阅读版")


def _finish_document_archive(wb, owner, mid, plan):
    # Post-commit callbacks have no relative order. Refresh the index only
    # after the final receipt is durable, including on the manual path.
    state = publish_document(wb, owner, mid, plan)
    try:
        wb.publish_index(mid, document_refresh=True)
    except (LiveError, OSError):
        # No paid request may be repeated because an optional link failed.
        logging.getLogger(__name__).warning("Meeting document index unavailable")
    return state


def register_minutes(app, wb):
    def local_only():
        require(
            request.remote_addr in {"127.0.0.1", "::1"},
            "纪要工作区与个人手记仅允许在本机访问",
            403,
        )

    def gate():
        require(wb.capabilities.get("minutes_v2"), "新版纪要尚未启用", 404)

    with wb.store.read_transaction() as db:
        has_history = bool(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_witness'"
            ).fetchone()
        )
    if wb.capabilities.get("minutes_v2") or has_history:
        from live.minutes_restore import install

        install(app, wb, init)

    def project(principal, mid, *, include_local_speakers=True):
        gate()
        with wb.store.read_transaction(fenced=True) as db:
            m = select_meeting(wb, db, principal, mid, True)
            return make_projection(
                wb,
                db,
                m,
                principal["id"],
                include_local_speakers=include_local_speakers,
            )

    def updates(principal, mid):
        notify_vault(wb, principal, mid, "after_minutes")

    @app.route("/live/v2/meetings/<mid>/minutes/budget", methods=["GET", "PUT"])
    def minutes_budget(mid):
        local_only()
        if request.method == "PUT":
            gate()
        with wb.provider_settings.lock:
            model = wb.provider_settings.current.model
            with (
                wb.store.transaction()
                if request.method == "PUT"
                else wb.store.read_transaction(fenced=True)
            ) as db:
                m = select_meeting(wb, db, g.member, mid, True)
                require(
                    wb.capabilities.get("minutes_v2") or head(db, m),
                    "新版纪要未启用",
                    404,
                )
                check_current(wb.store, db)
                if request.method == "PUT":
                    fees.configure(db, m, model, request.get_json(silent=True))
                return jsonify(
                    fees.status(
                        db,
                        m,
                        model,
                        estimate_stats=lambda: _budget_estimate_stats(wb, db, m),
                    )
                )

    @app.get("/live/v2/meetings/<mid>/minutes")
    def minutes_section(mid):
        local_only()
        # Read before the snapshot. A concurrent commit must never label old rows as current.
        wb.store.sync_external_version()
        ver_before = getattr(wb, "_home_version", wb.store.write_version)
        with wb.store.read_transaction(fenced=True) as db:
            m = select_meeting(wb, db, g.member, mid)
            principal = wb.store._acl(db, g.member, m["project_id"])
            if not wb.capabilities.get("minutes_v2") and not head(db, m):
                if principal["role"] != "owner" or not has_document(db, m, principal["id"]):
                    return jsonify(enabled=False)
            s = request.args.get("section", "focus")
            flt = request.args.get("filter", "all")
            role = request.args.get("role")
            display_shared = (
                (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
                or bool(m.get("display_shared"))
            )
            require(
                s in SECTIONS
                and flt
                in {"all", "mine", "initiated", "team", "pending_review", "history"}
                and role in (None, "assigned", "accepted", "lead", "assist"),
                "未知的分类或筛选",
                400,
            )
            if s == "personal" or flt in ("mine", "initiated") or role:
                require(principal["role"] == "owner", "私人视图仅本人可见", 403)
            check_current(wb.store, db)
            desired = request.args.get("run") or ""
            cursor = request.args.get("cursor") or ""
            draft = None
            file_state = None
            if s == "focus" and not cursor and principal["role"] == "owner":
                draft = read_draft(wb, db, m, principal["id"])
                if draft:
                    file_state = document_file(wb, db, m, draft)["state"]
            speaker_state = _speaker_projection_state(wb, db)
            probe = _cache_probe(wb, db)
            disk_sig = probe[-1] if probe is not None else None

            def representation_is_current():
                wb.store.sync_external_version()
                if probe is None or getattr(wb, "_home_version", wb.store.write_version) != ver_before:
                    return False
                _, db_path, _, write_version, signature = probe
                return (_cache_still_valid(wb, db, db_path, write_version, signature)
                        and _speaker_projection_state(wb, db) == speaker_state)

            etag_before = (
                '"min:'
                + stable(
                    [
                        wb.boot_id,
                        ver_before,
                        disk_sig,
                        m["project_id"],
                        mid,
                        principal["id"],
                        principal["role"],
                        int(bool(wb.capabilities.get("minutes_v2"))),
                        wb.capabilities.get("model_request_limit"),
                        speaker_state,
                        s,
                        flt,
                        role or "",
                        desired,
                        cursor,
                        file_state,
                        int(display_shared),
                    ]
                )[:32]
                + '"'
            )
            matched = match_if_none_match(request.headers.get("If-None-Match"), etag_before)
            if matched and representation_is_current():
                return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
            obj, cur_digest = make_projection(
                wb,
                db,
                m,
                principal["id"],
                allow_edits=principal["role"] == "owner" and not display_shared,
                return_digest=True,
            )
            if display_shared:
                obj = strip_private_continuity(obj)
                obj["title"] = "当前会议（共享展示）"
                obj["display_shared"] = True
                if isinstance(obj.get("sections"), dict):
                    obj["sections"]["personal"] = []
                    obj["sections"]["materials"] = []
            if desired:
                require(desired == obj["run"], "纪要已有新版，请重新查看", 409)
            if s == "focus" and not cursor and principal["role"] == "owner":
                if obj["run"]:
                    obj["reading"] = reading_payload(obj["sections"])
                if not display_shared:
                    from live.minutes_scope import draft_scope
                    obj["draft_scope"] = draft_scope(wb, db, m, principal["id"])
                    if m.get("private_draft"):
                        obj["private_draft"] = True
                    if delivery := m.get("summary", {}).get("draft_delivery"):
                        obj["draft_delivery"] = delivery
                if draft and not (display_shared and m.get("private_draft")):
                    obj["draft"] = {**draft, "suggestion": None} if display_shared else draft
                    obj["file_state"] = file_state
                summary = m.get("summary") or {}
                obj["mode"] = summary.get("minutes_mode", "verify" if obj["run"] else "draft")
                if obj["mode"] == "draft" and obj["state"] in ("running", "failed", "outcome_unknown", "cancelled"):
                    scope = page_scope(wb, m, transcript_digest(wb, db, m), principal["id"])
                    obj["draft_parts"] = [
                        {"index": ix, "markdown": json.loads(data)["markdown"]}
                        for ix, data in db.execute(
                            "SELECT ix,data FROM wb_minutes_page WHERE project=? AND mid=? AND scope=? "
                            "AND pass='reading-v1' ORDER BY ix", (m["project_id"], mid, scope))
                    ]
                    # Working notes are not publishable paragraphs.
                    obj["draft_pages_done"] = db.execute(
                        "SELECT count(*) FROM wb_minutes_page WHERE project=? AND mid=? AND scope=? "
                        "AND pass=?", (m["project_id"], mid, scope, READING_PASS)).fetchone()[0]
                issue = obj["generation_issue"]
                if issue.get("code") == "minutes_incomplete_slice":
                    from live.minutes_pipeline import catalog
                    spans = catalog(final_segments(wb, db, m, include_disputed=True))
                    first, last = spans.get(issue.get("first_span")), spans.get(issue.get("last_span"))
                    if first and last and summary.get("attempt", {}).get("input_epoch") == m.get("transcript_revision_epoch", 0):
                        issue.update(segment_id=first["segment_id"], revision=first["revision"],
                                     start_ms=first["start_ms"], end_ms=last["end_ms"])
            arr = obj.pop("sections")[s]
            locator_keys = []
            if display_shared and (s in ("personal", "materials") or flt in ("mine", "initiated") or role):
                arr = []
            elif s == "materials" and principal["role"] == "owner":
                # Display only to the owner in the local reader. Never feed
                # titles/passages to the minutes model, shared 03, vault export,
                # cross-meeting evidence or even the generic search endpoint.
                has_materials = (
                    db.execute(
                        "SELECT 1 FROM wb_local_material WHERE meeting_id=? LIMIT 1",
                        (mid,),
                    ).fetchone()
                    is not None
                )
                if has_materials:
                    from live.meeting_references import _passage_meta_synced

                    passage_table = (
                        "wb_local_passage_meta"
                        if _passage_meta_synced(db, meeting_id=mid)
                        else "wb_local_passage"
                    )
                    for doc in db.execute(
                        f"""SELECT m.doc_id,m.file_name,
                          (SELECT p.chunk_id FROM {passage_table} p WHERE p.meeting_id=m.meeting_id
                           AND p.doc_id=m.doc_id ORDER BY p.ordinal LIMIT 1)
                          FROM wb_local_material m WHERE m.meeting_id=? ORDER BY m.created_at,m.doc_id""",
                        (mid,),
                    ):
                        did, name, chunk = doc
                        if not chunk:
                            continue
                        locator_keys.append((did, chunk))
                        arr.append(
                            {
                                "id": "d-" + stable([did, chunk])[:24],
                                "kind": "material",
                                "text": name,
                                "fields": {},
                                "roles": {},
                                "status": "stated",
                                "source_refs": [],
                                "local_material_only": True,
                                "document_locator": {"doc_id": did, "chunk_id": chunk},
                            }
                        )
            if s == "actions" and not (display_shared and (flt in ("mine", "initiated") or role)):
                arr = [f for f in arr if matches_filter(f, flt, role)]
            binding = stable(
                [
                    m["project_id"],
                    mid,
                    principal["id"],
                    obj["revision"],
                    cur_digest,
                    s,
                    flt,
                    role,
                    locator_keys,
                    int(display_shared),
                ]
            )[:24]
            offset = 0
            if cursor:
                parts = cursor.split(":")
                require(
                    len(parts) == 2
                    and parts[0] == binding
                    and bool(re.fullmatch(r"[0-9]{1,9}", parts[1])),
                    "页面已发生变化，请从头查看",
                    409,
                )
                offset = int(parts[1])
            size = 50
            if principal["role"] == "owner" and active_minutes(wb, m):
                summary = m["summary"]
                attempt = summary.get("attempt", {})
                obj["progress"] = {
                    "generation": summary["generation"],
                    "phase": attempt.get("request_phase"),
                    "requests": attempt.get("request_no", 0),
                    "started_at": attempt.get("started_at"),
                    "correcting": bool(attempt.get("is_correction")),
                }
            if m.get("summary", {}).get("error") == "minutes_cancelled":
                obj["stopped"] = True
            read_only = not wb.capabilities.get("minutes_v2") or display_shared
            response = jsonify(
                **obj,
                section=s,
                read_only=read_only,
                editable=bool(not read_only and principal["role"] == "owner"),
                total=len(arr),
                items=arr[offset : offset + size],
                next_cursor=f"{binding}:{offset + size}"
                if offset + size < len(arr)
                else None,
            )
            if representation_is_current():
                response.headers["ETag"] = etag_before
            response.headers["Cache-Control"] = "no-store"
            return response

    @app.get("/live/v2/meetings/<mid>/minutes/search")
    def search_minutes(mid):
        local_only()
        term = request.args.get("q", "").strip()
        require(1 <= len(term) <= 200, "请输入1到200字查询", 400)
        norm = lambda x: unicodedata.normalize("NFKC", x).casefold()
        wb.store.sync_external_version()
        ver_before = getattr(wb, "_home_version", wb.store.write_version)
        with wb.store.read_transaction(fenced=True) as db:
            m = select_meeting(wb, db, g.member, mid)
            require(
                wb.capabilities.get("minutes_v2") or head(db, m), "新版纪要未启用", 404
            )
            principal = wb.store._acl(db, g.member, m["project_id"])
            display_shared = (
                (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
                or bool(m.get("display_shared"))
            )
            check_current(wb.store, db)
            cursor = request.args.get("cursor") or ""
            speaker_state = _speaker_projection_state(wb, db)
            probe = None if snapshot is not _DEFAULT_SNAPSHOT else _cache_probe(wb, db)
            disk_sig = probe[-1] if probe is not None else None

            def representation_is_current():
                wb.store.sync_external_version()
                if probe is None or getattr(wb, "_home_version", wb.store.write_version) != ver_before:
                    return False
                _, db_path, _, write_version, signature = probe
                return (
                    _cache_still_valid(wb, db, db_path, write_version, signature)
                    and _speaker_projection_state(wb, db) == speaker_state
                )

            etag_before = (
                '"minsrch:'
                + stable(
                    [
                        wb.boot_id,
                        ver_before,
                        disk_sig,
                        m["project_id"],
                        mid,
                        principal["id"],
                        principal["role"],
                        int(bool(wb.capabilities.get("minutes_v2"))),
                        wb.capabilities.get("model_request_limit"),
                        speaker_state,
                        "search",
                        norm(term),
                        cursor,
                        int(display_shared),
                    ]
                )[:32]
                + '"'
            )
            matched = match_if_none_match(request.headers.get("If-None-Match"), etag_before)
            if matched and representation_is_current():
                return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
            obj, cur_digest = make_projection(
                wb,
                db,
                m,
                principal["id"],
                allow_edits=principal["role"] == "owner" and not display_shared,
                return_digest=True,
            )
            if display_shared:
                obj = strip_private_continuity(obj)
                obj["title"] = "当前会议（共享展示）"
                obj["display_shared"] = True
                if isinstance(obj.get("sections"), dict):
                    obj["sections"]["personal"] = []
                    obj["sections"]["materials"] = []
            results = []
            seen = set()
            skip_sections = (
                ("focus", "overview", "personal", "materials", "sources")
                if display_shared
                else ("focus", "overview", "personal", "sources")
            )
            for section, rows in obj.pop("sections").items():
                if section in skip_sections:
                    continue
                for f in rows:
                    if f["id"] in seen:
                        continue
                    if display_shared and (f.get("kind") == "material" or f.get("local_material_only")):
                        continue
                    values = [
                        f["text"],
                        *f["fields"].values(),
                        *f["roles"].values(),
                        *(r["quote"] for r in f["source_refs"]),
                    ]
                    if any(norm(term) in norm(v) for v in values if isinstance(v, str)):
                        results.append(f)
                        seen.add(f["id"])
            binding = stable(
                [
                    m["project_id"],
                    mid,
                    principal["id"],
                    obj["revision"],
                    cur_digest,
                    "search",
                    norm(term),
                    int(display_shared),
                ]
            )[:24]
            offset = 0
            if cursor:
                parts = cursor.split(":")
                require(
                    len(parts) == 2
                    and parts[0] == binding
                    and re.fullmatch(r"[0-9]{1,9}", parts[1]),
                    "页面已发生变化",
                    409,
                )
                offset = int(parts[1])
            response = jsonify(
                **obj,
                section="search",
                read_only=not wb.capabilities.get("minutes_v2") or display_shared,
                total=len(results),
                items=results[offset : offset + 50],
                next_cursor=f"{binding}:{offset + 50}"
                if offset + 50 < len(results)
                else None,
            )
            if representation_is_current():
                response.headers["ETag"] = etag_before
            response.headers["Cache-Control"] = "no-store"
            return response

    @app.get("/live/v2/meetings/<mid>/personal-brief")
    def minute_personal(mid):
        local_only()
        with wb.store.read_transaction(fenced=True) as db:
            m = select_meeting(wb, db, g.member, mid, True)
            if (
                (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
                or bool(m.get("display_shared"))
            ):
                return jsonify(title="当前会议（共享展示）", display_shared=True, notes=[], actions=[], items=[])
        return jsonify(project(g.member, mid))

    @app.put("/live/v2/meetings/<mid>/minutes/draft")
    def edit_draft(mid):
        local_only()
        gate()
        body = request.get_json(silent=True)
        require(isinstance(body, dict) and type(body.get("revision")) is int, "请核对正文版本。", 400)
        dismiss = set(body) == {"revision", "dismiss_suggestion"} and body["dismiss_suggestion"] is True
        if not dismiss:
            require(set(body) <= {"revision", "markdown", "from_suggestion", "archive"}
                    and type(body.get("from_suggestion", False)) is bool
                    and type(body.get("archive", False)) is bool
                    and isinstance(body.get("markdown"), str)
                    and 0 < len(body["markdown"].strip()) <= 200000
                    and not re.search(r"[\x00\ud800-\udfff]", body["markdown"]),
                    "请填写纪要正文，最多 20 万字。", 400)
        with wb.store.transaction() as db:
            m = select_meeting(wb, db, g.member, mid, True)
            current = read_draft(wb, db, m, g.member["id"])
            require(current and current["revision"] == body["revision"], "纪要已更新，未覆盖新版本。", 409)
            key = document_owner(m, g.member["id"])
            if dismiss:
                require(current["suggestion"] is not None, "新稿已变化，请刷新。", 409)
                db.execute(
                    "UPDATE wb_minutes_draft SET rev=rev+1,suggestion=NULL,suggestion_input=NULL "
                    "WHERE project=? AND mid=? AND owner=?", (m["project_id"], mid, key),
                )
                set_document_privacy(db, m, g.member["id"], current=m.get("private_draft"), suggestion=False)
                wb._save(db, m)
                return jsonify(revision=body["revision"] + 1)
            # Keep an unchosen suggestion for the current transcript intact when
            # the owner continues polishing their own draft; purge superseded ones.
            latest = current["suggestion"] is not None and (
                body.get("from_suggestion") or current["suggestion"] in (body["markdown"], body["markdown"].strip()))
            require(not body.get("from_suggestion") or latest, "当前没有可采纳的新稿建议。", 409)
            cur_digest = transcript_digest(wb, db, m)
            if current["suggestion"] is not None and not latest:
                db.execute(
                    "UPDATE wb_minutes_draft SET rev=rev+1,body=?,manual=1,input=? "
                    "WHERE project=? AND mid=? AND owner=?",
                    (body["markdown"].strip(), cur_digest, m["project_id"], mid, key),
                )
            else:
                db.execute(
                    "UPDATE wb_minutes_draft SET rev=rev+1,body=?,manual=1,input=?,suggestion=NULL,suggestion_input=NULL "
                    "WHERE project=? AND mid=? AND owner=?",
                    (body["markdown"].strip(), cur_digest, m["project_id"], mid, key),
                )
                # Only a verbatim, independently authorized alternative can
                # replace a private baseline without inheriting its scope.
                clean_replacement = latest and current["suggestion"].strip() == body["markdown"].strip()
                private = (latest and m.get("private_suggestion")) or (m.get("private_draft") and not clean_replacement)
                set_document_privacy(db, m, g.member["id"], suggestion=False, current=private)
            plan = plan_document(wb, db, m, read_draft(wb, db, m, g.member["id"]),
                                 archive=body.get("archive", False))
            wb._event(db, m, "minutes.document_saved", {})
            wb._save(db, m)
        state = _finish_document_archive(wb, g.member, mid, plan)
        return jsonify(revision=body["revision"] + 1, file_state=state,
                       **({"private_draft": True} if m.get("private_draft") else {}))

    @app.post("/live/v2/meetings/<mid>/minutes/runs")
    def minutes_run(mid):
        local_only()
        gate()
        body = request.get_json(silent=True)
        require(
            isinstance(body, dict)
            and set(body) <= {"confirm_resend", "mode", "scope", "scope_version"}
            and (not {"scope", "scope_version"}.intersection(body)
                 or (body.get("mode") == "draft" and body.get("scope") in ("direct", "authorized", "all")
                     and isinstance(body.get("scope_version"), str)))
            and body.get("mode", "draft") in ("draft", "verify")
            and type(body.get("confirm_resend", False)) is bool,
            "生成选项无效",
            400,
        )
        with wb.store.read_transaction(fenced=True) as db:
            select_meeting(wb, db, g.member, mid, True)
        wb.retry_summary(g.member, mid, regenerate=True, v2=True, confirm_resend=body.get("confirm_resend", False),
                         draft_only=body.get("mode", "draft") == "draft",
                         scope=body.get("scope"), scope_version=body.get("scope_version"))
        return jsonify(state="pending"), 202

    @app.post("/live/v2/meetings/<mid>/minutes/runs/cancel")
    def minutes_cancel(mid):
        local_only()
        gate()
        body = request.get_json(silent=True)
        require(isinstance(body, dict) and set(body) == {"generation"}
                and type(body["generation"]) is int and body["generation"] > 0,
                "请指定当前整理轮次。", 400)
        return jsonify(state=wb.cancel_minutes(g.member, mid, body["generation"]))

    @app.post("/live/v2/meetings/<mid>/minutes/events")
    def minutes_edit(mid):
        local_only()
        gate()
        body = request.get_json(silent=True) or {}
        require(
            isinstance(body, dict)
            and not set(body)
            - {
                "key",
                "expected_revision",
                "fact_id",
                "field",
                "value",
                "action",
                "target_event",
                "source_index",
                "variant_index",
            }
            and isinstance(body.get("key"), str)
            and KEY.fullmatch(body["key"]),
            "修改参数无效",
            400,
        )
        with wb.store.transaction() as db:
            m = select_meeting(wb, db, g.member, mid, True)
            check_current(wb.store, db)
            p = m["project_id"]
            owner = g.member["id"]
            prior = db.execute(
                "SELECT owner,data,rev FROM wb_minutes_edit WHERE project=? AND mid=? AND id=?",
                (p, mid, body["key"]),
            ).fetchone()
            if prior:
                require(
                    prior[0] == owner and json.loads(prior[1]) == body,
                    "修改标识已使用",
                    409,
                )
                return jsonify(revision=prior[2], event_id=body["key"])
            h = head(db, m)
            require(
                h
                and type(body.get("expected_revision")) is int
                and body["expected_revision"] == h[1],
                "会议原文或纪要已更改，请重新核对",
                409,
            )
            item = db.execute(
                "SELECT input,coverage FROM wb_minutes_run WHERE project=? AND mid=? AND run=?",
                (p, mid, h[0]),
            ).fetchone()
            require(item is not None, "会议原文或纪要已更改，请重新核对", 409)
            seg_rev_map, card_ver_map, cur_digest = _snapshot_index_for_query(
                wb, db, m
            )
            action = body.get("action")
            field = body.get("field")
            value = body.get("value")
            raw_facts = None

            def _load_raw_facts():
                nonlocal raw_facts
                if raw_facts is None:
                    raw_facts = [
                        r[0]
                        for r in db.execute(
                            "SELECT data FROM wb_minutes_fact WHERE project=? AND mid=? AND run=? ORDER BY ord",
                            (p, mid, h[0]),
                        )
                    ]
                return raw_facts

            if action == "confirm":
                require(
                    field in EDIT_FIELDS
                    and isinstance(value, str)
                    and (len(value.strip()) in range(1, 801)
                         or (value == "" and field in {"assigned", "accepted", "lead", "team"}))
                    and isinstance(body.get("fact_id"), str),
                    "修改字段无效",
                    400,
                )
                fact_row = db.execute(
                    "SELECT data FROM wb_minutes_fact WHERE project=? AND mid=? AND run=? AND id=?",
                    (p, mid, h[0], body["fact_id"]),
                ).fetchone()
                if fact_row is None:
                    if body["fact_id"].startswith("s-"):
                        is_source_id = any(
                            "s-" + stable([r["segment_id"], r["revision"], r["start"], r["end"]])[:24] == body["fact_id"]
                            for raw in _load_raw_facts()
                            for r in json.loads(raw).get("source_refs", ())
                        )
                        require(is_source_id, "事项不存在", 404)
                        raise LiveError("请选择可修订的事实", 400)
                    raise LiveError("事项不存在", 404)
                matched = json.loads(fact_row[0])
                require(matched.get("kind") != "source", "请选择可修订的事实", 400)
                if field == "speaker":
                    idx = body.get("source_index")
                    require(
                        type(idx) is int and 0 <= idx < len(matched["source_refs"]),
                        "须选择具体原话",
                        400,
                    )
                    require(
                        _is_source_ref_current(seg_rev_map, matched["source_refs"][idx]),
                        "该段原话已更新，请重新核对原话后再确认发言人",
                        409,
                    )
                else:
                    require("source_index" not in body, "仅说话人确认接受原话位置", 400)
                if field == "status":
                    require(value in STATUSES, "事项状态无效", 400)
            elif action in ("choose_variant", "keep_variants"):
                require(
                    field in ("quantity", "due", "polarity")
                    and isinstance(body.get("fact_id"), str),
                    "候选字段无效",
                    400,
                )
                fact_row = db.execute(
                    "SELECT data FROM wb_minutes_fact WHERE project=? AND mid=? AND run=? AND id=?",
                    (p, mid, h[0], body["fact_id"]),
                ).fetchone()
                f = json.loads(fact_row[0]) if fact_row else {}
                choices = f.get("variants", {}).get(field) or []
                require(len(choices) > 1, "该字段没有待核的分歧值", 409)
                require(
                    (action == "keep_variants" and "variant_index" not in body)
                    or (
                        action == "choose_variant"
                        and type(body.get("variant_index")) is int
                        and body["variant_index"] in range(len(choices))
                    ),
                    "候选值无效",
                    400,
                )
            elif action == "rebind_task":
                obj, _ = _build_projection_from_parts(
                    wb,
                    db,
                    m,
                    owner,
                    h=h,
                    item=item,
                    seg_rev_map=seg_rev_map,
                    card_ver_map=card_ver_map,
                    cur_digest=cur_digest,
                    raw_facts=_load_raw_facts(),
                    allow_edits=True,
                    include_local_speakers=False,
                )
                current = next(
                    (
                        f
                        for f in obj["sections"]["actions"]
                        if f["id"] == body.get("fact_id")
                    ),
                    {},
                )
                require(
                    field == "task_lineage"
                    and current.get("requires_rebind")
                    and isinstance(value, str)
                    and (
                        value == "new" or value in current.get("possible_ancestors", [])
                    ),
                    "须核对当前任务及对应上版原件",
                    409,
                )
                if value != "new":
                    require(
                        not any(
                            f.get("task_anchor_fid") == value
                            for f in obj["sections"]["actions"]
                        ),
                        "这个上版任务已被关联，请先核对或撤回",
                        409,
                    )
            elif action == "undo":
                target = body.get("target_event")
                require(
                    isinstance(target, str) and KEY.fullmatch(target),
                    "请选择要撤回的修订",
                    400,
                )
                row = db.execute(
                    "SELECT id FROM wb_minutes_edit WHERE project=? AND mid=? AND run=? AND owner=? AND id=? AND event IN ('confirm','choose_variant','keep_variants','rebind_task')",
                    (p, mid, h[0], owner, target),
                ).fetchone()
                require(row, "找不到此修订", 404)
                require(
                    not db.execute(
                        "SELECT 1 FROM wb_minutes_edit WHERE project=? AND mid=? AND event='undo' AND json_extract(data,'$.target_event')=?",
                        (p, mid, target),
                    ).fetchone(),
                    "修订已经撤回",
                    409,
                )
            else:
                raise LiveError("未知操作", 400)
            rev = h[1] + 1
            db.execute(
                "INSERT INTO wb_minutes_edit VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    p,
                    mid,
                    body["key"],
                    owner,
                    h[0],
                    action,
                    rev,
                    encode(body),
                    time.time(),
                ),
            )
            db.execute(
                "UPDATE wb_minutes_head SET rev=? WHERE project=? AND mid=?",
                (rev, p, mid),
            )
            obj, _ = _build_projection_from_parts(
                wb,
                db,
                m,
                owner,
                h=(h[0], rev),
                item=item,
                seg_rev_map=seg_rev_map,
                card_ver_map=card_ver_map,
                cur_digest=cur_digest,
                raw_facts=_load_raw_facts(),
                allow_edits=True,
                include_local_speakers=False,
            )
            record = _review_archive(wb, db, m, obj)
            wb._save(db, m)
        updates(g.member, mid)
        return jsonify(
            revision=rev,
            event_id=body["key"],
            file_state=record.get("state", "save_failed"),
        )

    @app.get("/live/v2/meetings/<mid>/personal-notes")
    def personal_notes(mid):
        local_only()
        gate()
        with wb.store.read_transaction(fenced=True) as db:
            m = select_meeting(wb, db, g.member, mid, True)
            if (
                (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
                or bool(m.get("display_shared"))
            ):
                return jsonify(notes=[], display_shared=True)
            rows = db.execute(
                "SELECT id,rev,data FROM wb_minutes_note WHERE project=? AND mid=? AND owner=? AND NOT COALESCE(json_extract(data,'$.deleted'),0) ORDER BY id",
                (m["project_id"], mid, g.member["id"]),
            )
            return jsonify(
                notes=[{"id": r[0], "revision": r[1], **json.loads(r[2])} for r in rows]
            )

    @app.delete("/live/v2/meetings/<mid>/personal-notes/<nid>")
    def delete_personal_note(mid, nid):
        local_only()
        gate()
        body = request.get_json(silent=True)
        require(
            KEY.fullmatch(nid)
            and isinstance(body, dict)
            and set(body) == {"expected_revision"}
            and type(body["expected_revision"]) is int,
            "删除参数无效",
            400,
        )
        with wb.store.transaction() as db:
            m = select_meeting(wb, db, g.member, mid, True)
            keys = (m["project_id"], mid, g.member["id"], nid)
            row = db.execute(
                "SELECT rev,data FROM wb_minutes_note WHERE project=? AND mid=? AND owner=? AND id=?",
                keys,
            ).fetchone()
            require(row and not json.loads(row[1]).get("deleted"), "手记不存在", 404)
            require(row[0] == body["expected_revision"], "手记已更新", 409)
            db.execute(
                "UPDATE wb_minutes_note SET rev=?,data=? WHERE project=? AND mid=? AND owner=? AND id=?",
                (row[0] + 1, encode({"deleted": True}), *keys),
            )
        return jsonify(
            deleted=True, revision=row[0] + 1, residual="已另存的库文件不会被删除"
        )

    @app.put("/live/v2/meetings/<mid>/personal-notes/<nid>")
    def personal_note_edit(mid, nid):
        local_only()
        gate()
        body = request.get_json(silent=True)
        require(
            KEY.fullmatch(nid)
            and isinstance(body, dict)
            and not set(body) - {"expected_revision", "offset_ms", "text"}
            and isinstance(body.get("text"), str)
            and type(body.get("expected_revision")) is int
            and (
                body.get("offset_ms") is None
                or type(body["offset_ms"]) is int
                and 0 <= body["offset_ms"] < 2**53
            ),
            "手记字段无效",
            400,
        )
        require(
            len(body["text"]) <= 200000,
            "手记内容超过 200,000 字上限，请精简后重试。",
            400,
        )
        with wb.store.transaction() as db:
            m = select_meeting(wb, db, g.member, mid, True)
            keys = (m["project_id"], mid, g.member["id"], nid)
            row = db.execute(
                "SELECT rev,data FROM wb_minutes_note WHERE project=? AND mid=? AND owner=? AND id=?",
                keys,
            ).fetchone()
            rev = row[0] if row else 0
            require(
                not row or not json.loads(row[1]).get("deleted"),
                "原手记已删除，请用新手记保存",
                409,
            )
            require(body["expected_revision"] == rev, "手记已有新版本，原文已保留", 409)
            data = {"text": body["text"], "offset_ms": body.get("offset_ms")}
            db.execute(
                "INSERT INTO wb_minutes_note VALUES(?,?,?,?,?,?) ON CONFLICT(project,mid,owner,id) DO UPDATE SET rev=excluded.rev,data=excluded.data",
                (*keys, rev + 1, encode(data)),
            )
        notify_vault(wb, g.member, mid, "after_note")
        return jsonify(id=nid, revision=rev + 1, **data)

    return project


def page_scope(wb, m, transcript, owner, *, version=None):
    from live.minutes_pipeline import PROMPT_VERSION

    # Reuse only authorized source, model and prompt. Regenerating from a
    # different transcript, recipient or permission epoch cannot hit the cache.
    return stable(
        [
            version or PROMPT_VERSION,
            transcript,
            m.get("permissions"),
            m.get("title"),
            wb.capabilities.get("settings_revision"),
            m.get("authorization_generation"),
            owner,
        ]
    )


def page_callbacks(wb, actor, work):
    from live.minutes_pipeline import PROMPT_VERSION
    m = work["meeting"]
    p, mid = m["project_id"], m["id"]
    scope = page_scope(wb, m, work["minutes_transcript"], work.get("minutes_owner"))

    def operation(db, phase, ix):
        now = wb._meeting(db, actor, mid, True)
        wb.store._acl(db, actor, p, {"agent"})
        summary = now.get("summary", {})
        require(
            wb.capabilities.get("minutes_v2")
            and wb._grant_current(db, now, m)
            and scope == page_scope(wb, now, work["minutes_transcript"], work.get("minutes_owner"), version=PROMPT_VERSION)
            and now["state"] == "ended"
            and summary.get("lease_id") == work["lease_id"]
            and summary.get("state") == "running"
            and transcript_digest(wb, db, now) == work["minutes_transcript"],
            "纪要输入或授权已变更",
            409,
        )
        return (p, mid, scope, phase, ix)

    def load(phase, ix):
        with wb.store.read_transaction(fenced=True) as db:
            row = db.execute(
                "SELECT data FROM wb_minutes_page WHERE project=? AND mid=? AND scope=? AND pass=? AND ix=?",
                operation(db, phase, ix),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def save(phase, ix, data):
        with wb.store.transaction() as db:
            keys = operation(db, phase, ix)
            db.execute(
                "INSERT INTO wb_minutes_page VALUES(?,?,?,?,?,?) ON CONFLICT(project,mid,scope,pass,ix) DO UPDATE SET data=excluded.data",
                (*keys, encode(data)),
            )

    return {"load_page": load, "save_page": save}


def finish(wb, actor, work, result):
    owner = None
    with wb.store.transaction() as db:
        m = wb._hydrate_meeting_summary(
            db, wb._meeting(db, actor, work["meeting"]["id"], True)
        )
        wb.store._acl(db, actor, m["project_id"], {"agent"})
        summary = m["summary"]
        require(
            summary.get("state") == "running"
            and summary.get("lease_id") == work["lease_id"]
            and m["state"] == "ended"
            and wb.capabilities.get("minutes_v2")
            and wb._grant_current(db, m, work["meeting"]),
            "会议或授权已变化，忽略旧结果",
            409,
        )
        owner_id = work.get("minutes_owner")
        if owner_id:
            owner = wb.store._acl(db, {"id": owner_id}, m["project_id"], {"owner"})
        if "draft" in result:
            require(work.get("draft_only") and owner and isinstance(result["draft"], str)
                    and result["draft"].strip() and transcript_digest(wb, db, m) == work["minutes_transcript"],
                    "纪要内容或依据已变更", 409)
            # The active manual version wins even if the edit happened after
            # dispatch. A generated alternative must be explicitly adopted.
            text = result["draft"]
            grant = summary.get("draft_grant") or {}
            partial = grant.get("choice") == "authorized" and grant["total"] > len(work["segments"])
            previous = read_draft(wb, db, m, owner_id)
            suggest = bool(previous and (previous["manual"] or partial))
            set_document_privacy(db, m, owner_id, current=m.get("private_draft") if suggest else grant.get("private"),
                                 suggestion=suggest and grant.get("private"))
            if partial:
                text = (f"本篇依据已选的 {len(work['segments'])} 条发言整理，未包含另外 "
                        f"{grant['total'] - len(work['segments'])} 条。仅反映已选范围。\n\n" + text)
            db.execute(
                """INSERT INTO wb_minutes_draft(project,mid,owner,rev,input,body,manual)
                   VALUES(?,?,?,1,?,?,0) ON CONFLICT(project,mid,owner) DO UPDATE SET
                   rev=rev+1, input=CASE WHEN ? THEN input ELSE excluded.input END,
                   body=CASE WHEN ? THEN body ELSE excluded.body END,
                   suggestion=CASE WHEN ? THEN excluded.body END,
                   suggestion_input=CASE WHEN ? THEN excluded.input END""",
                (m["project_id"], m["id"], document_owner(m, owner_id), work["minutes_transcript"], text,
                 suggest, suggest, suggest, suggest),
            )
            document = read_draft(wb, db, m, owner_id)
            state = "local_only"
            if not document["suggestion"]:
                plan = plan_document(wb, db, m, document, archive=True)
                state = plan["state"]
                wb.store.notify_after_commit(db, lambda: _finish_document_archive(wb, owner, m["id"], plan))
            summary.setdefault("attempt", {}).update(file_state=state, accepted=True)
            summary["minutes_v2_requested"] = True
            wb._end_attempt(db, m, "completed")
            wb._save(db, m)
            db.execute("DELETE FROM wb_minutes_page WHERE project=? AND mid=? AND pass IN ('reading-v1','reading-v2',?)",
                       (m["project_id"], m["id"], READING_PASS))
            return None if document["suggestion"] or "recipient" in grant else owner
        source, cards, input_digest = snapshot(wb, db, m)
        original_digest = _basis_digest(source, []) if cards else input_digest
        require(original_digest == work["minutes_transcript"], "会议原始依据已变更", 409)
        require(result.get("minutes_v2") is True, "不能将旧版结果写为新版事实", 409)
        # A public answer may finish or be withdrawn during the model passes.
        # Persist only the cards and matching digest from this same transaction.
        result = {**result, "facts": [*result["facts"], *cards]}
        rev = write_run(db, m, work, result, input_digest=input_digest)
        obj = make_projection(wb, db, m, owner_id, include_local_speakers=False)
        current = _review_archive(wb, db, m, obj)
        summary.setdefault("attempt", {}).update(
            file_state=current["state"], accepted=True
        )
        summary["minutes_v2_revision"] = rev
        summary["minutes_v2_requested"] = True
        wb._end_attempt(db, m, "completed")
        wb._save(db, m)
        draft = read_draft(wb, db, m, owner_id)
        if not draft or not draft["manual"]:
            wb.business_memory.refresh_learning_sources(db, m)
        db.execute(
            "DELETE FROM wb_minutes_page WHERE project=? AND mid=? AND pass NOT IN ('reading-v1',?)",
            (m["project_id"], m["id"], READING_PASS),
        )
    wb.publish_index(m["id"])
    if hasattr(wb, "_notify_work"):
        wb._notify_work("learning")
    # Never auto-sync a transcript-derived assignment over a manual draft.
    return None if draft and draft["manual"] else owner


def original_hints(wb, db, meeting):
    """Read-only navigation hints for callers with existing model permissions.

    A template, note, owner edit, generated summary or vault passage is never a
    new model source. Retain the same transcript-only contracts as V1. Return
    None for a historical V1-only meeting; return empty for a stale V2 head.
    """
    if not head(db, meeting):
        return None
    proj = make_projection(wb, db, meeting, None, allow_edits=False)
    result = {"topics": [], "decisions": [], "actions": [], "open_questions": []}
    if not proj["complete"] or proj.get("basis_stale"):
        return result
    for target, secs in {
        "topics": ("focus", "discussion"),
        "decisions": ("decisions",),
        "actions": ("actions",),
        "open_questions": ("questions",),
    }.items():
        seen = set()
        for sec in secs:
            for f in proj["sections"][sec]:
                if f["id"] in seen or not active_status(f) or not f["source_refs"]:
                    continue
                refs = [
                    {
                        "segment_id": r["segment_id"],
                        "revision": r["revision"],
                        "quote": r["quote"],
                    }
                    for r in f["source_refs"]
                    if not r["disputed"]
                ]
                if refs:
                    result[target].append(
                        {"text": refs[0]["quote"], "source_refs": refs}
                    )
                    seen.add(f["id"])
    return result
