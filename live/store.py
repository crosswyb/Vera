"""Transactional pilot store. Only the API process writes this database.

LLM/retrieval/media calls happen outside transactions. Every late result has to
re-enter through a lease, meeting generation and field-version check.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import uuid
import weakref
from contextlib import contextmanager
from functools import cache
from pathlib import Path

from filelock import FileLock

from live.local_files import require_private_state_directory


FIELDS = ("name", "constraint", "evidence", "pending", "decision", "rationale")
SCHEMA_USER_VERSION = 2
SQLITE_CACHE_SIZE_KIB = -8192
SQLITE_WRITE_POOL_LIMIT = 1
SQLITE_READ_POOL_LIMIT = 4
SQLITE_FENCED_READ_POOL_LIMIT = 2
SQLITE_CACHED_STATEMENTS = 512
_UNFENCED_PROTECTED_TABLE_PREFIXES = (
    "wb_minutes_",
    "wb_local_material",
    "wb_local_passage",
    "wb_obsidian_",
)
_UNFENCED_READONLY_PRAGMAS = frozenset({
    "data_version",
    "query_only",
    "cache_size",
    "mmap_size",
    "temp_store",
    "user_version",
})
_UNFENCED_BUSY_TIMEOUT_RE = re.compile(r"\d+\Z")
_UNFENCED_SIGNED_INT_RE = re.compile(r"-?\d+\Z")
_UNFENCED_OBSIDIAN_PREFIX = "wb_obsidian_"
_UNFENCED_OBSIDIAN_PREFIX_BYTES = b"wb_obsidian_"
_UNFENCED_OBSIDIAN_DENY_MSG = "unfenced read denied for wb_obsidian_*"
_UNSET = object()
GHOST_REFERENCE_TABLES = (
    "wb_reference_fts",
    "wb_reference_fts_config",
    "wb_reference_fts_content",
    "wb_reference_fts_data",
    "wb_reference_fts_docsize",
    "wb_reference_fts_idx",
    "wb_reference_chunks",
)
_ORIG_SQLITE_CONNECT = sqlite3.connect
_FTS_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_FTS_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")

# The original stream boundary is encoded in the record id. Older rows
# may omit or disagree with the redundant JSON fields. Keep only those
# rows in a sparse index for the compatibility lookup.
WB_SEG_LEGACY_STREAM_WHERE = (
    "kind='wb_segment' AND json_extract(data,'$.audio_end_ms') IS NOT NULL AND "
    "instr(id,json_extract(data,'$.meeting_id') || ':' || json_extract(data,'$.capture_epoch') "
    "|| ':' || json_extract(data,'$.stream_id') || ':') IS NOT 1"
)
WB_MEETING_SUMMARY_ACTIVE_WHERE = (
    "kind='wb_meeting' AND json_extract(data,'$.summary.state') IN ('pending','running')"
)
WB_MEETING_AUDIT_ACTIVE_WHERE = (
    "kind='wb_meeting' AND json_extract(data,'$.claim_audit.state') IN ('pending','running')"
)
WB_MEETING_COORD_ACTIVE_WHERE = (
    "kind='wb_meeting' AND json_extract(data,'$.coordinator_state') IN ('pending','running','retry_wait')"
)
WB_MEETING_MERGED_ACTIVE_WHERE = (
    "kind='wb_meeting' AND json_extract(data,'$.merged_audio.state') IN ('pending','merging')"
)
# json_extract renders the array without insignificant whitespace. Do not
# depend on how an older writer indented or separated its object members.
WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE = (
    "kind='wb_meeting' AND json_extract(data,'$.state')='ended' AND ("
    "instr(json_extract(data,'$.recordings'),'\"archive_state\":\"pending\"')>0"
    " OR instr(json_extract(data,'$.recordings'),'\"archive_state\":\"converting\"')>0"
    " OR instr(json_extract(data,'$.recordings'),'\"archive_state\":\"cleanup\"')>0"
    ")"
)
WB_MEETING_NO_OUTPUT_ROOT_WHERE = (
    "kind='wb_meeting' AND (json_extract(data,'$.output_root') IS NULL OR json_extract(data,'$.output_root')='')"
)
WB_MEETING_RECOVER_EXTRA_WHERE = (
    "kind='wb_meeting' AND ("
    "json_extract(data,'$.transcript_archive_pending')=1"
    " OR json_extract(data,'$.audio_import.state')='processing'"
    " OR json_extract(data,'$.audio_retranscription.state')='processing'"
    " OR json_extract(data,'$.merged_audio.stage') IS NOT NULL"
    " OR json_extract(data,'$.transcript_reading.discard_stage.stage') IS NOT NULL"
    " OR json_extract(data,'$.transcript_reading.planned.stage') IS NOT NULL"
    " OR json_extract(data,'$.coordinator_retry') IS NOT NULL"
    " OR coalesce(json_extract(data,'$.capture.status'),'') NOT IN ('disconnected','stopped')"
    " OR data LIKE '%\"state\":\"recording\"%'"
    " OR data LIKE '%\"state\": \"recording\"%'"
    " OR data LIKE '%\"state\":\"copying\"%'"
    " OR data LIKE '%\"state\": \"copying\"%'"
    " OR data LIKE '%\"state\":\"unavailable\"%'"
    " OR data LIKE '%\"state\": \"unavailable\"%'"
    " OR data LIKE '%\"deferred_caf\"%'"
    ")"
)
WB_SEG_REORDERED_MID_EXPR = (
    "coalesce(json_extract(data,'$.meeting_id'), CASE WHEN instr(id,':')>1 THEN substr(id,1,instr(id,':')-1) END)"
)
# Match wb_segment_meta, including restored records without meeting_id.
WB_SEG_DUAL_PASS_WHERE = (
    "kind='wb_segment' AND json_extract(data,'$.type')='transcript.final'"
    " AND (CASE WHEN json_extract(data,'$.transcript_disputed') THEN 1 ELSE 0 END)=0"
    " AND (json_extract(data,'$.provider')='qwen_local'"
    " OR json_extract(data,'$.asr_state') IN ('pending_refinement','refined','fallback_unrefined'))"
)
WB_SEG_REORDERED_WHERE = (
    "kind='wb_segment'"
    " AND json_extract(data,'$.type')='transcript.final'"
    " AND json_extract(data,'$.transcript_order') IS NOT NULL"
    " AND (json_extract(data,'$.event_seq') IS NULL"
    "      OR json_extract(data,'$.transcript_order') != json_extract(data,'$.event_seq'))"
)
# File timestamps may reorder an otherwise live meeting, even when the file
# segment is outside the current page of event-sequence metadata.
WB_SEG_FILE_ORDER_WHERE = (
    "kind='wb_segment' AND json_extract(data,'$.type')='transcript.final'"
    " AND json_extract(data,'$.source')='file' AND json_extract(data,'$.audio_start_ms') IS NOT NULL"
)
WB_MEETING_NESTED_PATH_WHERE = (
    "kind='wb_meeting' AND ("
    "instr(coalesce(json_extract(data,'$.directory'),''), '/') > 0"
    " OR instr(coalesce(json_extract(data,'$.directory'),''), '..') > 0"
    " OR instr(coalesce(json_extract(data,'$.directory'),''), '/.') > 0"
    " OR instr(coalesce(json_extract(data,'$.directory'),''), '//') > 0"
    " OR coalesce(json_extract(data,'$.directory'),'') = '.'"
    " OR instr(coalesce(json_extract(data,'$.output_root'),''), '..') > 0"
    " OR instr(coalesce(json_extract(data,'$.output_root'),''), '/.') > 0"
    " OR instr(coalesce(json_extract(data,'$.output_root'),''), '//') > 0"
    ")"
)
# Split turns into disjoint sets at index time. One cached meeting ID is
# sufficient only if the other scope fields agree. Keep complex or legacy
# records in the sparse fallback index for exact inspection during removal.
_ASK_MID = "json_extract(data,'$.source_meeting_ids[0]')"
_ASK_SIMPLE_SOURCE_TESTS = [
    "json_type(data,'$.source_meeting_ids') IS 'array'",
    "json_array_length(data,'$.source_meeting_ids')=1",
    "json_type(data,'$.source_meeting_ids[0]') IS 'text'",
    f"{_ASK_MID} != ''",
    f"{_ASK_MID} NOT GLOB '*[^a-zA-Z0-9_-]*'",
    f"coalesce(json_extract(data,'$.meeting_id'),'') IN ('',{_ASK_MID})",
    f"coalesce(json_extract(data,'$.source'),'') IN ('',{_ASK_MID})",
]
for _field in ("provenance", "citations", "coverage"):
    _ASK_SIMPLE_SOURCE_TESTS.extend((
        f"coalesce(json_type(data,'$.{_field}'),'null') IN ('null','array')",
        f"coalesce(json_array_length(data,'$.{_field}'),0)<=1",
        f"coalesce(json_extract(data,'$.{_field}[0].meeting_id'),'') IN ('',{_ASK_MID})",
    ))
# CASE keeps dynamic JSON paths away from nonstandard identifiers, including
# legacy keys with dots and quotes. A remaining key means another grant exists.
_ASK_SIMPLE_SOURCE = (
    "CASE WHEN " + " AND ".join(_ASK_SIMPLE_SOURCE_TESTS)
    + " THEN CASE WHEN json_type(data,'$.authorized_sources') IS 'object'"
    + f" THEN json_remove(json_extract(data,'$.authorized_sources'),'$.'||{_ASK_MID})='{{}}'"
    + " ELSE 1 END ELSE 0 END"
)
WB_ASK_TURN_SINGLE_MID_WHERE = f"kind='wb_ask_turn' AND ({_ASK_SIMPLE_SOURCE})"
WB_ASK_TURN_MULTI_OR_LEGACY_WHERE = f"kind='wb_ask_turn' AND NOT ({_ASK_SIMPLE_SOURCE})"
WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE = (
    "kind='wb_ask_turn'"
    " AND json_extract(data,'$.status')!='forgotten'"
    " AND json_extract(data,'$.artifact_receipt') IS NOT NULL"
)
WB_OBS_ART_MTOK_WHERE = (
    "kind='wb_obsidian_artifact'"
    " AND json_extract(data,'$.state')='written'"
    " AND json_extract(data,'$.meeting_token') IS NOT NULL"
)
WB_OBS_ART_XMID_WHERE = (
    "kind='wb_obsidian_artifact'"
    " AND json_extract(data,'$.state')='written'"
    " AND (json_extract(data,'$.meeting_token') IS NULL"
    "      OR (json_extract(data,'$.kind')='knowledge'"
    "          AND (json_type(data,'$.knowledge_sources') IS NOT 'array'"
    "               OR json_array_length(data,'$.knowledge_sources')!=1"
    "               OR json_extract(data,'$.knowledge_sources[0]')!=json_extract(data,'$.meeting_id'))))"
)
WB_OBS_ART_KNOW_SOURCES_WHERE = (
    "kind='wb_obsidian_artifact'"
    " AND json_type(data,'$.knowledge_sources')='array'"
)
WB_OBS_ART_SERIES_WHERE = (
    "kind='wb_obsidian_artifact'"
    " AND json_extract(data,'$.series') IS NOT NULL"
)
WB_OBS_BIND_REUSABLE_WHERE = (
    "kind='wb_obsidian_binding'"
    " AND json_extract(data,'$.scope')='reusable'"
)
WB_OBS_REL_SOURCE_MID_WHERE = (
    "kind='wb_obsidian_binding'"
    " AND json_extract(data,'$.source_mid') IS NOT NULL"
)
WB_SPK_OWNER_REC_WHERE = (
    "kind IN ('wb_speaker_profile','wb_speaker_profile_sample',"
    "'wb_speaker_named_reading','wb_speaker_local_grant')"
)
# With one owner in sqlite_stat1, SQLite can cost equality as a full scan.
# A closed range on the same parameter keeps exact owner matching and a seek.
WB_SPK_OWNER_LOOKUP = (
    f"{WB_SPK_OWNER_REC_WHERE} AND json_extract(data,'$.project_id')=?1"
    " AND json_extract(data,'$.owner_id') BETWEEN ?2 AND ?2"
)
WB_SPK_SAMPLE_ACTIVE_WHERE = (
    "kind='wb_speaker_profile_sample'"
    " AND json_extract(data,'$.state')!='removed'"
)
WB_SPK_EV_HIST_ACTIVE_WHERE = (
    "kind='wb_speaker_evidence_history'"
    " AND json_extract(data,'$.enabled')=1"
)
WB_SPK_EV_LINK_PERSON_WHERE = (
    "kind IN ('wb_speaker_evidence_link','wb_speaker_evidence_history')"
    " AND json_extract(data,'$.person_id') IS NOT NULL"
)
_ETAG_TOKEN_RE = re.compile(r'(?:W/)?"[^"]*"')


# Raw text is only a prefilter. Older JSON writers may spell an ASCII
# identifier with a Unicode escape or escape its slash. In those rows the
# exact JSON comparison must decide membership.
JSON_IDENTIFIER_CANDIDATE = r" AND (instr(data,?)>0 OR instr(data,'\u')>0 OR instr(data,'\/')>0)"


def safe_json_instr_needle(value):
    """Return an identifier eligible for the JSON_IDENTIFIER_CANDIDATE filter."""
    if (
        isinstance(value, str)
        and value
        and value.isascii()
        and '"' not in value
        and "\\" not in value
        and all(ord(ch) >= 32 for ch in value)
    ):
        return value
    return None


def _etag_opaque(tag):
    if not isinstance(tag, str):
        return ""
    s = tag.strip()
    if s.startswith("W/"):
        s = s[2:].strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        if inner.endswith("-gzip"):
            inner = inner[:-5]
        return inner
    return ""


def match_if_none_match(header_value, current_etag):
    """RFC 9110 §8.8.3.2 weak ETag comparison supporting W/ and -gzip variants.

    Returns the matched entity-tag token to echo in a 304 ETag header, or None.
    """
    if not header_value or not current_etag:
        return None
    target = _etag_opaque(current_etag)
    if not target:
        return None
    for candidate in _ETAG_TOKEN_RE.findall(header_value):
        if _etag_opaque(candidate) == target:
            return candidate
    return None


def database_files_signature(db_path):
    """Observe the database and WAL without opening files held by SQLite."""
    def signature(path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    return signature(db_path), signature(db_path + "-wal")


def fts_segment_tokens(text):
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).casefold()
    tokens = [w[i:i + 2] for w in _FTS_CJK_RUN_RE.findall(norm) for i in range(len(w) - 1)]
    tokens.extend(_FTS_ASCII_WORD_RE.findall(norm))
    return " ".join(dict.fromkeys(tokens))


def uid(prefix):
    return prefix + "-" + uuid.uuid4().hex[:16]


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class LiveError(Exception):
    def __init__(self, message, status=400, **details):
        super().__init__(message)
        self.status, self.details = status, details


def require(condition, message="没有此操作的权限", status=403, **details):
    if not condition:
        raise LiveError(message, status, **details)


class _PooledConnection(sqlite3.Connection):
    """Only managed, current read snapshots may reuse a writer-local check."""

    writable_blob_opened = False

    def cursor(self, *args, **kwargs):
        cursor = super().cursor(*args, **kwargs)
        self.handles.add(cursor)
        return cursor

    # sqlite3's convenience methods bypass an overridden cursor().
    def execute(self, sql, parameters=(), /):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters, /):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script, /):
        return self.cursor().executescript(sql_script)

    if hasattr(sqlite3.Connection, "blobopen"):
        def blobopen(self, *args, **kwargs):
            blob = super().blobopen(*args, **kwargs)
            if not kwargs.get("readonly", False):
                # Incremental writes bypass UPDATE triggers, even after closing the handle.
                self.writable_blob_opened = True
            self.handles.add(blob)
            return blob

    def idle_writer_confirms(self, check):
        store = self.store_ref()
        if store is None:
            return False
        tx = getattr(store._tx_local, "active", {}).get(self)
        if not tx or not tx[0]:
            return False
        # Never wait for a busy writer or issue SQL while holding the pool lock.
        with store._pool_lock:
            writer = store._write_pool.pop() if store._write_pool else None
        if writer is None:
            return False
        try:
            current = os.stat(store._resolved_path)
            return (writer.file_identity == self.file_identity == (current.st_dev, current.st_ino)
                    and check(writer) and store.snapshot_external_version(self) is not None)
        except (OSError, sqlite3.Error):
            return False
        finally:
            store._release_conn(writer, write=True)


def _unfenced_read_authorizer(action, arg1, arg2, _dbname, _source):
    """Default-deny SQLite C-engine authorizer permanently pinned on unfenced read connections."""
    if action == sqlite3.SQLITE_READ:
        if not arg1 or arg1.lower().startswith(_UNFENCED_PROTECTED_TABLE_PREFIXES):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        if not arg1:
            return sqlite3.SQLITE_DENY
        pragma = arg1.lower()
        if arg2 is None and pragma in _UNFENCED_READONLY_PRAGMAS:
            return sqlite3.SQLITE_OK
        if pragma == "busy_timeout" and (
            arg2 is None or (isinstance(arg2, str) and _UNFENCED_BUSY_TIMEOUT_RE.fullmatch(arg2) is not None)
        ):
            return sqlite3.SQLITE_OK
        if pragma == "cache_size" and isinstance(arg2, str) and _UNFENCED_SIGNED_INT_RE.fullmatch(arg2) is not None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def _is_forbidden_obsidian_kind(value):
    if type(value) is str:
        if len(value) < 12:
            return False
        c0 = value[0]
        if c0 == "w" or c0 == "W":
            return value[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX
        if c0 == "%" or c0 == "*":
            stripped = value.lstrip("%*")
            return len(stripped) >= 12 and (stripped[0] == "w" or stripped[0] == "W") and stripped[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX
        return False
    if isinstance(value, str):
        stripped = value.lstrip("%*")
        return len(stripped) >= 12 and stripped[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value[:64]).lstrip(b"%*")
        return len(raw) >= 12 and raw[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX_BYTES
    return False


def _check_unfenced_params(parameters):
    t = type(parameters)
    if t is tuple or t is list:
        for value in parameters:
            if type(value) is str:
                if len(value) >= 12:
                    c0 = value[0]
                    if c0 == "w" or c0 == "W":
                        if value[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX:
                            raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
                    elif c0 == "%" or c0 == "*":
                        stripped = value.lstrip("%*")
                        if len(stripped) >= 12 and stripped[:12].lower() == _UNFENCED_OBSIDIAN_PREFIX:
                            raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
            elif value is not None and type(value) is not int and type(value) is not float:
                if _is_forbidden_obsidian_kind(value):
                    raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
        return parameters
    if t is dict or isinstance(parameters, dict):
        for value in parameters.values():
            if _is_forbidden_obsidian_kind(value):
                raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
        return parameters
    if hasattr(parameters, "values"):
        for value in parameters.values():
            if _is_forbidden_obsidian_kind(value):
                raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
        return parameters
    materialized = tuple(parameters)
    for value in materialized:
        if _is_forbidden_obsidian_kind(value):
            raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
    return materialized


class _UnfencedReadCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=_UNSET):
        conn = self.connection
        if sql not in conn._safe_sql:
            conn._check_sql(sql)
        if parameters is _UNSET:
            return super().execute(sql)
        return super().execute(sql, _check_unfenced_params(parameters))

    def executemany(self, sql, seq_of_parameters):
        conn = self.connection
        if sql not in conn._safe_sql:
            conn._check_sql(sql)
        checked_seq = [_check_unfenced_params(params) for params in seq_of_parameters]
        return super().executemany(sql, checked_seq)

    def executescript(self, sql_script):
        if isinstance(sql_script, str) and _UNFENCED_OBSIDIAN_PREFIX in sql_script.lower():
            raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
        return super().executescript(sql_script)


class _UnfencedReadConnection(_PooledConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._safe_sql = set()
        self._authorizer_locked = False

    def _install_unfenced_authorizer(self):
        super().set_authorizer(_unfenced_read_authorizer)
        self._authorizer_locked = True

    def set_authorizer(self, authorizer_callback):
        if self._authorizer_locked:
            raise sqlite3.DatabaseError("cannot modify authorizer on unfenced read connection")
        return super().set_authorizer(authorizer_callback)

    def _check_sql(self, sql):
        if isinstance(sql, str):
            if _UNFENCED_OBSIDIAN_PREFIX in sql.lower():
                raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)
            if len(self._safe_sql) >= SQLITE_CACHED_STATEMENTS:
                self._safe_sql.clear()
            self._safe_sql.add(sql)

    def cursor(self, factory=None):
        if factory is None:
            return super().cursor(_UnfencedReadCursor)
        if isinstance(factory, type) and issubclass(factory, _UnfencedReadCursor):
            return super().cursor(factory)
        raise sqlite3.DatabaseError("custom cursor factory not allowed on unfenced read connection")

    # _PooledConnection routes all convenience methods through the tracked
    # cursor above. Check SQL and bindings exactly once in _UnfencedReadCursor.
    def backup(self, *args, **kwargs):
        raise sqlite3.DatabaseError("backup is not allowed on unfenced read connection")

    def iterdump(self, *args, **kwargs):
        raise sqlite3.DatabaseError("iterdump is not allowed on unfenced read connection")


class LiveStore:
    _instances = weakref.WeakSet()
    _instances_lock = threading.Lock()

    @classmethod
    def close_for_path(cls, path):
        target = Path(path).expanduser().resolve()
        with cls._instances_lock:
            stores = list(cls._instances)
        for store in stores:
            try:
                if store.path.expanduser().resolve() == target:
                    store.close()
            except OSError:
                pass

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        require_private_state_directory(self.path.parent)
        self._resolved_path = str(self.path.resolve())
        # A file can be moved between stat() and SQLite's open(). Only the
        # schema lock below may create it, including for version probes.
        self._existing_db_uri = self.path.absolute().as_uri() + "?mode=rw"
        self.write_version = 0
        self._auth_version = 0
        self._auth_db_version = 0
        self._version_lock = threading.Lock()
        self._tx_local = threading.local()
        self._version_probe_lock = threading.RLock()
        self._probe_conn = None
        self._probe_conn_file_id = None
        self._last_probe_dv = None
        self._invalidation_listeners = []
        self._close_hooks = []
        self.external_version = 0
        self._pool_lock = threading.Lock()
        self._write_pool = []
        self._held_connections = {}
        self._unfenced_read_pool = []
        self._fenced_read_pool = []
        self._read_pool = self._unfenced_read_pool
        self._commit_notifications = {}
        self._read_conn_dv = {}
        self._auth_cache_version = -1
        self._auth_cache = {}
        self._member_acl_cache = {}
        with self._instances_lock:
            self._instances.add(self)
        with FileLock(str(self.path) + ".schema.lock", timeout=10):
            # Only schema setup may create a new file. The pool must compare
            # its inode before opening and must never recreate a missing store.
            if not self.path.exists():
                self.path.touch(mode=0o600, exist_ok=False)
            setup_db, poolable = self._acquire_conn(write=True)
            try:
                if (setup_db.execute("PRAGMA journal_mode").fetchone()[0] or "").lower() != "wal":
                    setup_db.execute("PRAGMA journal_mode=WAL")
            finally:
                self._release_conn(setup_db, write=True, reusable=poolable)
            with self.transaction() as db:
                db.execute("CREATE TABLE IF NOT EXISTS records(kind TEXT,id TEXT,data TEXT NOT NULL,PRIMARY KEY(kind,id))")
                db.execute("CREATE TABLE IF NOT EXISTS events(meeting TEXT,seq INTEGER,source TEXT,data TEXT NOT NULL,PRIMARY KEY(meeting,seq),UNIQUE(meeting,source))")
                db.execute("CREATE TABLE IF NOT EXISTS ops(artifact TEXT,seq INTEGER,op_id TEXT,digest TEXT,data TEXT NOT NULL,PRIMARY KEY(artifact,seq),UNIQUE(artifact,op_id))")
                existing_index_sql = {r[0]: r[1] for r in db.execute("SELECT name, sql FROM sqlite_master WHERE type='index'")}
                existing_indexes = set(existing_index_sql)
                expected_indexes = {
                    "idx_records_meeting_id", "idx_records_project_id", "idx_records_state", "idx_records_bm_job_status",
                    "idx_records_reading_due",
                    "idx_events_non_interim_seq", "idx_events_speech_diag", "idx_events_interim",
                    "idx_events_non_interim_id", "idx_events_final_seg", "idx_events_prunable",
                    "idx_events_file_watermark", "idx_wb_seg_file_order",
                    "idx_records_seg_disputed", "idx_wb_seg_relisten_support", "idx_wb_seg_manual_corr",
                    "idx_wb_m_audio_digest",
                    "idx_wb_m_summary_state_v2", "idx_wb_m_audit_state_v2", "idx_wb_m_coord_state_v2",
                    "idx_wb_m_merged_state_v2", "idx_wb_doc_meta_unsaved", "idx_wb_m_active_del",
                    "idx_wb_m_audio_arch_pend_v2", "idx_wb_m_no_output_root", "idx_wb_m_recover_extra",
                    "idx_wb_seg_reordered_v2", "idx_wb_m_dir", "idx_wb_m_out_root", "idx_wb_m_nested_path_v2",
                    "idx_wb_seg_dual_pass",
                    "wb_feishu_dispatch", "wb_feishu_versions",
                    "idx_feishu_job_proj_created", "idx_feishu_receipt_proj_del", "idx_feishu_receipt_exp",
                    "idx_feishu_job_mtg_pending", "idx_feishu_job_awaiting",
                    "idx_spk_analysis_job_id", "idx_wb_local_material_mid_created",
                    "idx_wb_q_meta_mid", "idx_wb_d_meta_mid", "idx_wb_seg_meta_seq", "idx_wb_seg_meta_seq_id",
                    "idx_wb_seg_stream_audio_end", "idx_wb_seg_stream_legacy",
                    "idx_wb_seg_meta_disputed", "idx_wb_seg_meta_retracted", "idx_wb_seg_meta_nonfinal",
                    "idx_wb_seg_fts_dirty",
                    "idx_wb_ask_turn_single_mid", "idx_wb_ask_turn_multi_or_legacy", "idx_wb_ask_turn_active_artifact",
                    "idx_wb_obs_art_mtok", "idx_wb_obs_art_xmid", "idx_wb_obs_art_know_sources", "idx_wb_obs_bind_reusable",
                    "idx_wb_obs_art_series", "idx_wb_obs_rel_source_mid",
                    "idx_wb_spk_owner_rec", "idx_wb_spk_sample_proj_active",
                    "idx_wb_spk_ev_hist_active", "idx_wb_spk_ev_link_person",
                    "idx_obs_binding_source_binding",
                }
                for obsolete in (
                    "idx_events_non_interim",
                    "idx_wb_m_summary_state",
                    "idx_wb_m_audit_state",
                    "idx_wb_m_coord_state",
                    "idx_wb_m_merged_state",
                    "idx_wb_m_audio_arch_pend",
                    "idx_wb_m_nested_path",
                    "idx_wb_seg_reordered",
                ):
                    if obsolete in existing_indexes:
                        db.execute(f"DROP INDEX IF EXISTS {obsolete}")
                # Schema-drift checks always run so modified/legacy definitions
                # are replaced even when all index names are present.
                archive_index = "idx_wb_m_audio_arch_pend_v2"
                archive_sql = f"CREATE INDEX {archive_index} ON records(id) WHERE {WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE}"
                if existing_index_sql.get(archive_index) != archive_sql:
                    db.execute(f"DROP INDEX IF EXISTS {archive_index}")
                    db.execute(archive_sql)
                    existing_indexes.discard(archive_index)
                # The legacy stream index did not cover the record id.
                stream_index = "idx_wb_seg_stream_audio_end"
                if stream_index in existing_indexes:
                    columns = db.execute("PRAGMA index_info(idx_wb_seg_stream_audio_end)").fetchall()
                    if len(columns) != 8 or columns[-1][2] != "id":
                        db.execute("DROP INDEX idx_wb_seg_stream_audio_end")
                        existing_indexes.discard(stream_index)
                for name, keys, predicate in (
                    ("idx_wb_ask_turn_single_mid", "json_extract(data,'$.source_meeting_ids[0]'), id",
                     WB_ASK_TURN_SINGLE_MID_WHERE),
                    ("idx_wb_ask_turn_multi_or_legacy", "id", WB_ASK_TURN_MULTI_OR_LEGACY_WHERE),
                ):
                    sql = f"CREATE INDEX {name} ON records(json_extract(data,'$.project'), {keys}) WHERE {predicate}"
                    if existing_index_sql.get(name) != sql:
                        db.execute(f"DROP INDEX IF EXISTS {name}")
                        db.execute(sql)
                        existing_indexes.discard(name)
                if not expected_indexes <= existing_indexes:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_records_meeting_id ON records(kind, json_extract(data, '$.meeting_id'))")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_records_project_id
                        ON records(kind, json_extract(data, '$.project_id'))
                        WHERE kind IN ('member','wb_voice_local_meeting','wb_voice_local_profile','wb_voice_local_sample')""")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_records_state ON records(kind, json_extract(data, '$.state'))")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_records_bm_job_status ON records(kind, json_extract(data, '$.status')) WHERE kind='wb_business_memory_job'")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_records_reading_due
                        ON records(json_extract(data, '$.transcript_reading.not_before'), id)
                        WHERE kind='wb_meeting' AND json_extract(data, '$.transcript_reading.state')='pending'""")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_records_seg_disputed ON records(kind, id) WHERE kind='wb_segment' AND json_extract(data, '$.transcript_disputed')=1")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_relisten_support ON records(kind, id) WHERE kind='wb_segment' AND json_type(data,'$.relisten_support')='object'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_manual_corr ON records(kind, id) WHERE kind='wb_segment' AND json_extract(data,'$.manually_corrected')=1")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_non_interim_seq ON events(meeting, seq) WHERE json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_speech_diag ON events(meeting, seq) WHERE json_extract(data, '$.type') IN ('asr.error','asr.status','asr.gap','audio.error','audio.gap')")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_interim ON events(meeting, seq) WHERE json_extract(data, '$.type')='transcript.interim'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_non_interim_id ON events(meeting, json_extract(data, '$.id')) WHERE json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_final_seg ON events(meeting, json_extract(data, '$.actor_ref'), json_extract(data, '$.payload.segment_id'), seq) WHERE json_extract(data, '$.type')='transcript.final'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_events_prunable ON events(meeting, json_extract(data, '$.type'), seq) WHERE json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted')")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_events_file_watermark ON events(
                        meeting, json_extract(data,'$.payload.capture_epoch'), json_extract(data,'$.payload.stream_id'),
                        CAST(json_extract(data,'$.payload.seq') AS INTEGER))
                        WHERE substr(json_extract(data,'$.payload.stream_id'),1,5)='file-'""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_seg_file_order
                        ON records(id) WHERE {WB_SEG_FILE_ORDER_WHERE}""")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_summary_state_v2 ON records(json_extract(data,'$.summary.state'), id) WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE}")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_audit_state_v2 ON records(json_extract(data,'$.claim_audit.state'), id) WHERE {WB_MEETING_AUDIT_ACTIVE_WHERE}")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_coord_state_v2 ON records(json_extract(data,'$.coordinator_state'), id) WHERE {WB_MEETING_COORD_ACTIVE_WHERE}")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_merged_state_v2 ON records(json_extract(data,'$.merged_audio.state'), id) WHERE {WB_MEETING_MERGED_ACTIVE_WHERE}")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_wb_m_active_del ON records(json_extract(data,'$.state'), id) WHERE kind='wb_meeting' AND json_extract(data,'$.state') IN ('active','deleting')")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_wb_m_audio_digest
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.audio_import.audio_digest'), id)
                        WHERE kind='wb_meeting' AND json_extract(data,'$.audio_import.audio_digest') IS NOT NULL""")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_no_output_root ON records(id) WHERE {WB_MEETING_NO_OUTPUT_ROOT_WHERE}")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_recover_extra ON records(id) WHERE {WB_MEETING_RECOVER_EXTRA_WHERE}")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_seg_reordered_v2
                        ON records({WB_SEG_REORDERED_MID_EXPR}, json_extract(data,'$.transcript_order'), coalesce(json_extract(data,'$.event_seq'), 0))
                        WHERE {WB_SEG_REORDERED_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_seg_dual_pass
                        ON records({WB_SEG_REORDERED_MID_EXPR}, json_extract(data,'$.event_seq'), json_extract(data,'$.asr_state'))
                        WHERE {WB_SEG_DUAL_PASS_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_seg_stream_legacy
                        ON records(id) WHERE {WB_SEG_LEGACY_STREAM_WHERE}""")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_wb_seg_stream_audio_end
                        ON records(
                            kind,
                            json_extract(data,'$.meeting_id'),
                            json_extract(data,'$.capture_epoch'),
                            json_extract(data,'$.stream_id'),
                            json_extract(data,'$.audio_end_ms'),
                            json_extract(data,'$.type'),
                            json_extract(data,'$.transcript_disputed'),
                            id
                        ) WHERE kind='wb_segment' AND json_extract(data,'$.audio_end_ms') IS NOT NULL""")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_wb_m_dir ON records(json_extract(data,'$.directory'), id) WHERE kind='wb_meeting'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_wb_m_out_root ON records(json_extract(data,'$.output_root'), id) WHERE kind='wb_meeting'")
                    db.execute(f"CREATE INDEX IF NOT EXISTS idx_wb_m_nested_path_v2 ON records(id) WHERE {WB_MEETING_NESTED_PATH_WHERE}")
                    db.execute("CREATE INDEX IF NOT EXISTS wb_feishu_dispatch ON records(json_extract(data,'$.state'),json_extract(data,'$.updated_at')) WHERE kind='wb_feishu_job'")
                    db.execute("CREATE INDEX IF NOT EXISTS wb_feishu_versions ON records(json_extract(data,'$.question_id'),json_extract(data,'$.revision'),json_extract(data,'$.created_at')) WHERE kind='wb_feishu_job'")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_ask_turn_active_artifact
                        ON records(json_extract(data,'$.project'), id)
                        WHERE {WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_art_mtok
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner'), json_extract(data,'$.meeting_token'))
                        WHERE {WB_OBS_ART_MTOK_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_art_xmid
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner'), id)
                        WHERE {WB_OBS_ART_XMID_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_art_know_sources
                        ON records(json_extract(data,'$.project_id'), id)
                        WHERE {WB_OBS_ART_KNOW_SOURCES_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_art_series
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner'), json_extract(data,'$.vault_id'), json_extract(data,'$.series'))
                        WHERE {WB_OBS_ART_SERIES_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_bind_reusable
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner'), json_extract(data,'$.vault_id'), id)
                        WHERE {WB_OBS_BIND_REUSABLE_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_obs_rel_source_mid
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.source_mid'))
                        WHERE {WB_OBS_REL_SOURCE_MID_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_spk_owner_rec
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner_id'), kind)
                        WHERE {WB_SPK_OWNER_REC_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_spk_sample_proj_active
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.state'), id)
                        WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_spk_ev_hist_active
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner_id'), json_extract(data,'$.purpose'), json_extract(data,'$.expires_at'), json_extract(data,'$.meeting_id'))
                        WHERE {WB_SPK_EV_HIST_ACTIVE_WHERE}""")
                    db.execute(f"""CREATE INDEX IF NOT EXISTS idx_wb_spk_ev_link_person
                        ON records(kind, json_extract(data,'$.project_id'), json_extract(data,'$.owner_id'), json_extract(data,'$.person_id'), id)
                        WHERE {WB_SPK_EV_LINK_PERSON_WHERE}""")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_proj_created ON records(json_extract(data,'$.project_id'), json_extract(data,'$.created_at') DESC, id) WHERE kind='wb_feishu_job'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_mtg_pending ON records(json_extract(data,'$.meeting_id'), json_extract(data,'$.project_id'), json_extract(data,'$.created_at') DESC, id) WHERE kind='wb_feishu_job' AND json_extract(data,'$.state') IN ('awaiting','unknown')")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_awaiting ON records(json_extract(data,'$.project_id'), coalesce(json_extract(data,'$.created_at'), 0) DESC, id) WHERE kind='wb_feishu_job' AND json_extract(data,'$.state')='awaiting'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_receipt_proj_del ON records(json_extract(data,'$.project_id'), json_extract(data,'$.deleted_at') DESC, id) WHERE kind='wb_feishu_deleted_receipt'")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_receipt_exp ON records(json_extract(data,'$.expires_at'), id) WHERE kind='wb_feishu_deleted_receipt' AND json_extract(data,'$.expires_at') IS NOT NULL")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_spk_analysis_job_id
                        ON records(json_extract(data,'$.project_id'), json_extract(data,'$.analysis_job.job_id'))
                        WHERE kind='wb_voice_local_meeting' AND json_extract(data,'$.analysis_job.job_id') IS NOT NULL""")
                    db.execute("""CREATE INDEX IF NOT EXISTS idx_obs_binding_source_binding
                        ON records(json_extract(data,'$.vault_id'), json_extract(data,'$.source_binding'))
                        WHERE kind='wb_obsidian_binding' AND json_extract(data,'$.source_binding') IS NOT NULL""")
                self._init_derived_schema(db, existing_indexes=existing_indexes)
                if db.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_USER_VERSION:
                    self.run_storage_migration_v2(db)
                self.init_local_materials(db, existing_indexes=existing_indexes)
                if not expected_indexes <= existing_indexes:
                    self._analyze_if_populated(db)
                auth_ver = self._read_auth_db_version(db)
                if auth_ver is not None:
                    self._auth_db_version = auth_ver
        with self._version_probe_lock:
            self._last_probe_dv = self._read_probe_data_version()
        self._chmod_files()

    @staticmethod
    def _analyze_if_populated(db):
        """Run ANALYZE only when records has enough rows to avoid tiny-table stat1 skew."""
        has_stat1_tbl = bool(
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'").fetchone()
        )
        sample_count = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM records LIMIT 25)").fetchone()[0]
        if sample_count >= 25:
            db.execute("ANALYZE")
        elif has_stat1_tbl:
            has_pk_stat = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_stat1 WHERE tbl='records' AND idx='sqlite_autoindex_records_1' LIMIT 1"
                ).fetchone()
            )
            if has_pk_stat and sample_count >= 10:
                db.execute("ANALYZE")
            elif has_pk_stat:
                db.execute("DELETE FROM sqlite_stat1 WHERE tbl='records'")

    @staticmethod
    def init_local_materials(db, *, existing_indexes=None):
        # Additive tables, intentionally not the experimental v3 "wb_reference_*" schema.
        db.execute("""CREATE TABLE IF NOT EXISTS wb_local_material(
            doc_id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL, file_name TEXT NOT NULL,
            chunk_count INTEGER NOT NULL, created_at REAL NOT NULL, extraction_note TEXT NOT NULL DEFAULT '',
            UNIQUE(meeting_id, file_name))""")
        if existing_indexes is None or "idx_wb_local_material_mid_created" not in existing_indexes:
            db.execute("""CREATE INDEX IF NOT EXISTS idx_wb_local_material_mid_created
                ON wb_local_material(meeting_id, created_at, doc_id)""")
        if "extraction_note" not in {row[1] for row in db.execute("PRAGMA table_info(wb_local_material)")}:
            db.execute("ALTER TABLE wb_local_material ADD COLUMN extraction_note TEXT NOT NULL DEFAULT ''")
            db.execute("""UPDATE wb_local_material SET extraction_note='旧版资料未记录逐页提取情况，仅检索已提取的文字。'
                          WHERE lower(file_name) LIKE '%.pdf'""")
        LiveStore.init_local_material_maintenance(db)
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS wb_local_passage USING fts5(
            meeting_id UNINDEXED, doc_id UNINDEXED, chunk_id UNINDEXED, ordinal UNINDEXED,
            locator_label UNINDEXED, text, tokenize='trigram')""")

    @staticmethod
    def init_local_material_maintenance(db):
        # The marker contains only generations, not names or reference content.
        # An existing FTS table may have historical deleted postings even when
        # there are no logical attachment rows left; mark it on first upgrade.
        had_index = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage'"
        ).fetchone())
        db.execute("""CREATE TABLE IF NOT EXISTS wb_local_material_maintenance(
            id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL,
            maintained_generation INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO wb_local_material_maintenance VALUES(1,?,0)", (int(had_index),))

    @staticmethod
    def local_material_maintenance_pending(db):
        row = db.execute("""SELECT generation,maintained_generation
                            FROM wb_local_material_maintenance WHERE id=1""").fetchone()
        return bool(row and row[0] > row[1])

    WB_META_INDEX_SPECS = {
        "wb_segment": (
            "wb_segment_meta",
            frozenset(("trg_wb_seg_meta_ins_v5", "trg_wb_seg_meta_upd_v5", "trg_wb_seg_meta_del_v5")),
            frozenset((
                "trg_wb_seg_meta_ins", "trg_wb_seg_meta_upd", "trg_wb_seg_meta_del",
                "trg_wb_seg_meta_ins_v2", "trg_wb_seg_meta_upd_v2", "trg_wb_seg_meta_del_v2",
                "trg_wb_seg_meta_ins_v3", "trg_wb_seg_meta_upd_v3", "trg_wb_seg_meta_del_v3",
                "trg_wb_seg_meta_ins_v4", "trg_wb_seg_meta_upd_v4", "trg_wb_seg_meta_del_v4",
            )),
        ),
        "wb_question": (
            "wb_question_meta",
            frozenset(("trg_wb_q_meta_ins_v2", "trg_wb_q_meta_upd_v2", "trg_wb_q_meta_del_v2")),
            frozenset(("trg_wb_q_meta_ins", "trg_wb_q_meta_upd", "trg_wb_q_meta_del")),
        ),
        "wb_document": (
            "wb_document_meta",
            frozenset(("trg_wb_d_meta_ins_v2", "trg_wb_d_meta_upd_v2", "trg_wb_d_meta_del_v2")),
            frozenset(("trg_wb_d_meta_ins", "trg_wb_d_meta_upd", "trg_wb_d_meta_del")),
        ),
    }

    # Schema and deletion must agree on the complete cleanup, including FTS.
    # An older writer may have installed a different body under the same name.
    WB_META_DELETE_TRIGGERS = {
        "trg_wb_q_meta_del_v2": "CREATE TRIGGER trg_wb_q_meta_del_v2 AFTER DELETE ON records "
                                "WHEN OLD.kind='wb_question' BEGIN DELETE FROM wb_question_meta WHERE id=OLD.id; END",
        "trg_wb_d_meta_del_v2": "CREATE TRIGGER trg_wb_d_meta_del_v2 AFTER DELETE ON records "
                                "WHEN OLD.kind='wb_document' BEGIN DELETE FROM wb_document_meta WHERE id=OLD.id; END",
        "trg_wb_seg_meta_del_v5": """CREATE TRIGGER trg_wb_seg_meta_del_v5 AFTER DELETE ON records WHEN OLD.kind='wb_segment' BEGIN
                DELETE FROM wb_segment_meta WHERE id=OLD.id;
                DELETE FROM wb_segment_fts WHERE rowid IN (SELECT rowid FROM wb_segment_fts_state WHERE id=OLD.id);
                DELETE FROM wb_segment_fts_state WHERE id=OLD.id;
            END""",
    }

    @staticmethod
    @cache
    def _segment_write_triggers():
        seg_mid_expr = "coalesce(json_extract(NEW.data,'$.meeting_id'), CASE WHEN instr(NEW.id,':')>1 THEN substr(NEW.id,1,instr(NEW.id,':')-1) END)"
        s_meta_upsert = f"""INSERT INTO wb_segment_meta(id, meeting_id, event_seq, type, transcript_disputed, text_len)
                VALUES (NEW.id, {seg_mid_expr}, json_extract(NEW.data,'$.event_seq'),
                        json_extract(NEW.data,'$.type'), CASE WHEN json_extract(NEW.data,'$.transcript_disputed') THEN 1 ELSE 0 END,
                        length(coalesce(json_extract(NEW.data,'$.text'),'')))
                ON CONFLICT(id) DO UPDATE SET
                    meeting_id=excluded.meeting_id, event_seq=excluded.event_seq, type=excluded.type,
                    transcript_disputed=excluded.transcript_disputed, text_len=excluded.text_len;"""
        s_fts_dirty = """INSERT INTO wb_segment_fts_state(id, dirty)
                SELECT NEW.id, 1 WHERE json_extract(NEW.data,'$.type')='transcript.final'
                ON CONFLICT(id) DO UPDATE SET dirty=1;"""
        insert = (
            "CREATE TRIGGER trg_wb_seg_meta_ins_v5 AFTER INSERT ON records WHEN NEW.kind='wb_segment' BEGIN "
            f"{s_meta_upsert} {s_fts_dirty} END"
        )
        update = f"""CREATE TRIGGER trg_wb_seg_meta_upd_v5 AFTER UPDATE ON records WHEN NEW.kind='wb_segment' BEGIN
                DELETE FROM wb_segment_meta WHERE id=OLD.id AND OLD.id!=NEW.id;
                DELETE FROM wb_segment_fts WHERE OLD.id!=NEW.id AND rowid IN (SELECT rowid FROM wb_segment_fts_state WHERE id=OLD.id);
                DELETE FROM wb_segment_fts_state WHERE id=OLD.id AND OLD.id!=NEW.id;
                {s_meta_upsert}
                DELETE FROM wb_segment_fts
                WHERE json_extract(OLD.data,'$.type')='transcript.final'
                  AND coalesce(json_extract(NEW.data,'$.type'),'')!='transcript.final'
                  AND rowid IN (SELECT rowid FROM wb_segment_fts_state WHERE id=NEW.id);
                DELETE FROM wb_segment_fts_state
                WHERE json_extract(OLD.data,'$.type')='transcript.final'
                  AND coalesce(json_extract(NEW.data,'$.type'),'')!='transcript.final'
                  AND id=NEW.id;
                {s_fts_dirty}
            END"""
        return {"trg_wb_seg_meta_ins_v5": insert, "trg_wb_seg_meta_upd_v5": update}

    @classmethod
    def meta_index_trusted(cls, db, kind, *, existing_triggers=None, existing_tables=None, meeting_id=None):
        """Check projection prerequisites. Equal counts cannot establish ownership."""
        spec = cls.WB_META_INDEX_SPECS.get(kind)
        if spec is None:
            return False
        meta_tbl, expected_trgs, legacy_trgs = spec
        if existing_tables is None:
            existing_tables = {
                r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        if meta_tbl not in existing_tables:
            return False
        if existing_triggers is None:
            existing_triggers = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='records'"
                )
            }
        if not (expected_trgs <= existing_triggers) or bool(legacy_trgs & existing_triggers):
            return False
        if kind == "wb_segment":
            writers = cls._segment_write_triggers()
            current = db.execute(
                """SELECT count(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='records'
                   AND sql IN (?,?,?)""",
                (*writers.values(), cls.WB_META_DELETE_TRIGGERS["trg_wb_seg_meta_del_v5"]),
            ).fetchone()[0]
            if current != 3:
                return False
        if meeting_id is not None:
            # Both counts are indexed by meeting. Avoid scanning unrelated
            # projects on each delete, including in the ordinary healthy case.
            meta_count, rec_count = db.execute(
                f"SELECT (SELECT COUNT(*) FROM {meta_tbl} WHERE meeting_id=?), "
                "(SELECT COUNT(*) FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?)",
                (meeting_id, kind, meeting_id),
            ).fetchone()
            if kind == "wb_segment" and meta_count > rec_count:
                rec_count += db.execute(
                    "SELECT COUNT(*) FROM records WHERE kind='wb_segment' AND id>=? AND id<? "
                    "AND json_extract(data,'$.meeting_id') IS NULL",
                    (meeting_id + ":", meeting_id + ";"),
                ).fetchone()[0]
            return meta_count == rec_count
        meta_count, rec_count, has_null_mid = db.execute(
            f"SELECT (SELECT COUNT(*) FROM {meta_tbl}), "
            "(SELECT COUNT(*) FROM records WHERE kind=?), "
            f"(SELECT 1 FROM {meta_tbl} WHERE meeting_id IS NULL LIMIT 1)",
            (kind,),
        ).fetchone()
        return meta_count == rec_count and has_null_mid is None

    @classmethod
    def ensure_deletion_indexes(cls, db, mid=None):
        # A downgrade can remove a trigger or a whole derived table while
        # this process is open. Repair in the same write transaction before
        # any record deletion, including the first, owner-scoped fence.
        definitions = dict(db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='records'"
        ))
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"wb_segment_fts", "wb_segment_fts_state"}
        required.update(spec[0] for spec in cls.WB_META_INDEX_SPECS.values())
        if not required <= tables or any(
            definitions.get(name) != sql for name, sql in cls.WB_META_DELETE_TRIGGERS.items()
        ):
            cls._init_derived_schema(db, force_rebuild=True)
            return
        if mid is None:
            return
        if not all(
            cls.meta_index_trusted(db, kind, existing_triggers=definitions.keys(), existing_tables=tables, meeting_id=mid)
            for kind in cls.WB_META_INDEX_SPECS
        ) or db.execute(
            """SELECT 1 FROM wb_segment_meta AS sm
               LEFT JOIN wb_segment_fts_state AS st ON st.id=sm.id
               LEFT JOIN wb_segment_fts AS f ON f.rowid=st.rowid
               WHERE sm.meeting_id=? AND sm.type='transcript.final'
                 AND (st.id IS NULL OR (f.rowid IS NOT NULL AND f.seg_key IS NOT sm.id))
               LIMIT 1""",
            (mid,),
        ).fetchone():
            cls._init_derived_schema(db, force_rebuild=True)

    @staticmethod
    def _init_derived_schema(db, *, force_rebuild=False, existing_indexes=None):
        db.execute("""CREATE TABLE IF NOT EXISTS wb_question_meta(
            id TEXT PRIMARY KEY, meeting_id TEXT, title TEXT, state TEXT,
            origin TEXT, manual_requested INTEGER, created_at REAL, updated_at REAL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS wb_document_meta(
            id TEXT PRIMARY KEY, meeting_id TEXT, question_id TEXT, question_version INTEGER,
            state TEXT, basis_stale INTEGER, path TEXT, hash TEXT, created_at REAL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS wb_segment_meta(
            id TEXT PRIMARY KEY, meeting_id TEXT, event_seq INTEGER, type TEXT,
            transcript_disputed INTEGER, text_len INTEGER
        )""")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS wb_segment_fts USING fts5(seg_key UNINDEXED, mid UNINDEXED, tokens, tokenize='unicode61')")
        db.execute("CREATE TABLE IF NOT EXISTS wb_segment_fts_state(id TEXT PRIMARY KEY, dirty INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS wb_auth_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
        db.execute("INSERT OR IGNORE INTO wb_auth_meta VALUES(1, 0)")
        derived_indexes = {
            "idx_wb_q_meta_mid", "idx_wb_d_meta_mid", "idx_wb_doc_meta_unsaved",
            "idx_wb_seg_meta_seq", "idx_wb_seg_meta_seq_id", "idx_wb_seg_meta_disputed",
            "idx_wb_seg_meta_retracted", "idx_wb_seg_meta_nonfinal", "idx_wb_seg_fts_dirty",
        }
        if existing_indexes is None or not derived_indexes <= existing_indexes:
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_q_meta_mid ON wb_question_meta(meeting_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_d_meta_mid ON wb_document_meta(meeting_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_doc_meta_unsaved ON wb_document_meta(meeting_id) WHERE state IN ('pending','save_failed')")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_meta_seq ON wb_segment_meta(meeting_id, event_seq)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_meta_seq_id ON wb_segment_meta(meeting_id, event_seq, id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_meta_disputed ON wb_segment_meta(transcript_disputed, meeting_id, event_seq) WHERE transcript_disputed=1")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_meta_retracted ON wb_segment_meta(meeting_id, id) WHERE type='transcript.retracted'")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_meta_nonfinal ON wb_segment_meta(id) WHERE type IS NOT 'transcript.final'")
            db.execute("CREATE INDEX IF NOT EXISTS idx_wb_seg_fts_dirty ON wb_segment_fts_state(dirty) WHERE dirty=1")

        # Pure built-in SQL triggers using ON CONFLICT DO UPDATE (safe under outer ON CONFLICT statements).
        expected_triggers = {
            "trg_wb_auth_meta_ins", "trg_wb_auth_meta_upd", "trg_wb_auth_meta_del",
        }
        # An older app can recreate V4 alongside V5. Upgrade again even if
        # every current trigger is present, so interim writes stay out of FTS.
        legacy_triggers = set()
        for _, exp_trgs, leg_trgs in LiveStore.WB_META_INDEX_SPECS.values():
            expected_triggers |= exp_trgs
            legacy_triggers |= leg_trgs
        definitions = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"))
        existing_triggers = definitions.keys()
        triggers_rebuilt = (
            force_rebuild
            or not expected_triggers <= existing_triggers
            or bool(legacy_triggers & existing_triggers)
            or not LiveStore._segment_write_triggers().items() <= definitions.items()
            or not LiveStore.WB_META_DELETE_TRIGGERS.items() <= definitions.items()
        )
        if triggers_rebuilt:
            for name in sorted((legacy_triggers | expected_triggers) & existing_triggers):
                db.execute(f"DROP TRIGGER IF EXISTS {name}")

            q_upsert = """INSERT INTO wb_question_meta(id, meeting_id, title, state, origin, manual_requested, created_at, updated_at)
                VALUES (NEW.id, json_extract(NEW.data,'$.meeting_id'), json_extract(NEW.data,'$.title'), json_extract(NEW.data,'$.state'),
                        json_extract(NEW.data,'$.origin'), json_extract(NEW.data,'$.manual_requested'),
                        json_extract(NEW.data,'$.created_at'), json_extract(NEW.data,'$.updated_at'))
                ON CONFLICT(id) DO UPDATE SET
                    meeting_id=excluded.meeting_id, title=excluded.title, state=excluded.state,
                    origin=excluded.origin, manual_requested=excluded.manual_requested,
                    created_at=excluded.created_at, updated_at=excluded.updated_at;"""
            db.execute(f"CREATE TRIGGER trg_wb_q_meta_ins_v2 AFTER INSERT ON records WHEN NEW.kind='wb_question' BEGIN {q_upsert} END")
            db.execute(f"CREATE TRIGGER trg_wb_q_meta_upd_v2 AFTER UPDATE ON records WHEN NEW.kind='wb_question' BEGIN DELETE FROM wb_question_meta WHERE id=OLD.id AND OLD.id!=NEW.id; {q_upsert} END")

            d_upsert = """INSERT INTO wb_document_meta(id, meeting_id, question_id, question_version, state, basis_stale, path, hash, created_at)
                VALUES (NEW.id, json_extract(NEW.data,'$.meeting_id'), json_extract(NEW.data,'$.question_id'),
                        json_extract(NEW.data,'$.question_version'), json_extract(NEW.data,'$.state'),
                        json_extract(NEW.data,'$.basis_stale'), json_extract(NEW.data,'$.path'),
                        json_extract(NEW.data,'$.hash'), json_extract(NEW.data,'$.created_at'))
                ON CONFLICT(id) DO UPDATE SET
                    meeting_id=excluded.meeting_id, question_id=excluded.question_id,
                    question_version=excluded.question_version, state=excluded.state,
                    basis_stale=excluded.basis_stale, path=excluded.path,
                    hash=excluded.hash, created_at=excluded.created_at;"""
            db.execute(f"CREATE TRIGGER trg_wb_d_meta_ins_v2 AFTER INSERT ON records WHEN NEW.kind='wb_document' BEGIN {d_upsert} END")
            db.execute(f"CREATE TRIGGER trg_wb_d_meta_upd_v2 AFTER UPDATE ON records WHEN NEW.kind='wb_document' BEGIN DELETE FROM wb_document_meta WHERE id=OLD.id AND OLD.id!=NEW.id; {d_upsert} END")

            for sql in LiveStore._segment_write_triggers().values():
                db.execute(sql)
            for sql in LiveStore.WB_META_DELETE_TRIGGERS.values():
                db.execute(sql)
            db.execute("""CREATE TRIGGER trg_wb_auth_meta_ins AFTER INSERT ON records
                WHEN NEW.kind IN ('member','credential')
                BEGIN UPDATE wb_auth_meta SET version=version+1 WHERE singleton=1; END""")
            db.execute("""CREATE TRIGGER trg_wb_auth_meta_upd AFTER UPDATE ON records
                WHEN OLD.kind IN ('member','credential') OR NEW.kind IN ('member','credential')
                BEGIN UPDATE wb_auth_meta SET version=version+1 WHERE singleton=1; END""")
            db.execute("""CREATE TRIGGER trg_wb_auth_meta_del AFTER DELETE ON records
                WHEN OLD.kind IN ('member','credential')
                BEGIN UPDATE wb_auth_meta SET version=version+1 WHERE singleton=1; END""")

        if (triggers_rebuilt
                or db.execute("SELECT COUNT(*) FROM wb_question_meta").fetchone()[0] != db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_question'").fetchone()[0]):
            db.execute("DELETE FROM wb_question_meta")
            db.execute("""INSERT INTO wb_question_meta(id, meeting_id, title, state, origin, manual_requested, created_at, updated_at)
                SELECT id, json_extract(data,'$.meeting_id'), json_extract(data,'$.title'), json_extract(data,'$.state'),
                       json_extract(data,'$.origin'), json_extract(data,'$.manual_requested'),
                       json_extract(data,'$.created_at'), json_extract(data,'$.updated_at')
                FROM records WHERE kind='wb_question'""")
        if (triggers_rebuilt
                or db.execute("SELECT COUNT(*) FROM wb_document_meta").fetchone()[0] != db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_document'").fetchone()[0]):
            db.execute("DELETE FROM wb_document_meta")
            db.execute("""INSERT INTO wb_document_meta(id, meeting_id, question_id, question_version, state, basis_stale, path, hash, created_at)
                SELECT id, json_extract(data,'$.meeting_id'), json_extract(data,'$.question_id'),
                       json_extract(data,'$.question_version'), json_extract(data,'$.state'),
                       json_extract(data,'$.basis_stale'), json_extract(data,'$.path'),
                       json_extract(data,'$.hash'), json_extract(data,'$.created_at')
                FROM records WHERE kind='wb_document'""")
        seg_count = db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_segment'").fetchone()[0]
        seg_meta_count = db.execute("SELECT COUNT(*) FROM wb_segment_meta").fetchone()[0]
        if (triggers_rebuilt
                or seg_meta_count != seg_count
                or db.execute("SELECT 1 FROM wb_segment_meta WHERE meeting_id IS NULL LIMIT 1").fetchone()):
            db.execute("DELETE FROM wb_segment_meta")
            db.execute("""INSERT INTO wb_segment_meta(id, meeting_id, event_seq, type, transcript_disputed, text_len)
                SELECT id,
                       coalesce(json_extract(data,'$.meeting_id'), CASE WHEN instr(id,':')>1 THEN substr(id,1,instr(id,':')-1) END),
                       json_extract(data,'$.event_seq'),
                       json_extract(data,'$.type'), CASE WHEN json_extract(data,'$.transcript_disputed') THEN 1 ELSE 0 END,
                       length(coalesce(json_extract(data,'$.text'),''))
                FROM records WHERE kind='wb_segment'""")
            seg_meta_count = seg_count
        non_final_count = db.execute(
            "SELECT COUNT(*) FROM wb_segment_meta WHERE type IS NOT 'transcript.final'"
        ).fetchone()[0]
        final_seg_count = seg_meta_count - non_final_count
        if triggers_rebuilt or db.execute("SELECT COUNT(*) FROM wb_segment_fts_state").fetchone()[0] != final_seg_count:
            db.execute("DELETE FROM wb_segment_fts")
            db.execute("DELETE FROM wb_segment_fts_state")
            db.execute("INSERT INTO wb_segment_fts_state(id, dirty) SELECT id, 1 FROM wb_segment_meta WHERE type='transcript.final'")
        LiveStore.sync_dirty_segment_fts(db)
        LiveStore._init_speaker_dep_seq(db)

    @classmethod
    def _init_speaker_dep_seq(cls, db):
        db.execute("CREATE TABLE IF NOT EXISTS wb_speaker_dep_seq(scope TEXT PRIMARY KEY, seq INTEGER NOT NULL)")
        expected = cls._speaker_dep_triggers()
        prior = {f"trg_wb_spk_dep_{kind}_{op}_v1"
                 for kind in ("seg", "spk") for op in ("ins", "upd", "del")}
        existing = dict(db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'trg_wb_spk_dep_*'"
        ))
        if expected.items() <= existing.items() and not existing.keys() & prior:
            return
        for name in sorted(existing.keys() & (prior | expected.keys())):
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
        # Changes made while a trigger was absent cannot be reconstructed from
        # the counters. Invalidate all pre-existing named-reading fingerprints.
        db.execute("""INSERT INTO wb_speaker_dep_seq(scope,seq) VALUES('person:all',1)
                      ON CONFLICT(scope) DO UPDATE SET seq=seq+1""")
        for sql in expected.values():
            db.execute(sql)

    @staticmethod
    @cache
    def _speaker_dep_triggers():
        def scope(side):
            # Match final_segments and the attribution readers: canonical keys
            # take precedence over redundant fields written by older versions.
            mid = (f"CASE WHEN instr({side}.id,':')>1 THEN substr({side}.id,1,instr({side}.id,':')-1) "
                   f"ELSE coalesce(json_extract({side}.data,'$.meeting_id'),{side}.id) END")
            return (
                f"CASE {side}.kind "
                f"WHEN 'wb_segment' THEN CASE WHEN coalesce(json_extract({side}.data,'$.type'),'')"
                f"!='transcript.interim' THEN 'seg:' || {mid} END "
                f"WHEN 'wb_speaker_stable_window' THEN 'win:' || {mid} "
                f"WHEN 'wb_speaker_local_label' THEN 'lbl:' || {mid} "
                f"WHEN 'wb_speaker_evidence_link' THEN 'lnk:' || {mid} "
                "WHEN 'wb_speaker_evidence_person' THEN 'person:all' END"
            )

        # A single trigger per operation keeps unrelated records off these
        # write paths. Moving a record invalidates both scopes, exactly once.
        new, old = scope("NEW"), scope("OLD")
        definitions = {}
        for op, action, expr in (("ins", "INSERT", new), ("del", "DELETE", old)):
            name = f"trg_wb_spk_dep_{op}_v2"
            definitions[name] = f"""CREATE TRIGGER {name} AFTER {action} ON records
                WHEN ({expr}) IS NOT NULL BEGIN
                    INSERT INTO wb_speaker_dep_seq(scope, seq) VALUES ({expr}, 1)
                    ON CONFLICT(scope) DO UPDATE SET seq=seq+1;
                END"""
        definitions["trg_wb_spk_dep_upd_v2"] = f"""CREATE TRIGGER trg_wb_spk_dep_upd_v2 AFTER UPDATE ON records
            WHEN ({new}) IS NOT NULL OR ({old}) IS NOT NULL BEGIN
                INSERT INTO wb_speaker_dep_seq(scope, seq)
                SELECT key, 1 FROM (SELECT {new} AS key UNION SELECT {old}) WHERE key IS NOT NULL
                ON CONFLICT(scope) DO UPDATE SET seq=seq+1;
            END"""
        return definitions

    @classmethod
    def speaker_dep_seq(cls, db, scope):
        """A sequence is trustworthy only while all three writers implement its contract."""
        try:
            row = db.execute(
                """SELECT COALESCE((SELECT seq FROM wb_speaker_dep_seq WHERE scope=?), 0)
                   WHERE (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='records'
                          AND sql IN (?,?,?))=3""",
                (scope, *cls._speaker_dep_triggers().values()),
            ).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row and type(row[0]) is int else None

    @staticmethod
    def sync_dirty_segment_fts(db):
        dirty_rows = db.execute(
            """SELECT st.rowid, st.id, s.id,
                      coalesce(json_extract(s.data,'$.meeting_id'), CASE WHEN instr(s.id,':')>1 THEN substr(s.id,1,instr(s.id,':')-1) END),
                      json_extract(s.data,'$.type'), json_extract(s.data,'$.text')
               FROM wb_segment_fts_state AS st
               LEFT JOIN records AS s ON s.kind='wb_segment' AND s.id=st.id
               WHERE st.dirty=1"""
        ).fetchall()
        if not dirty_rows:
            return 0
        for fts_rowid, state_id, seg_key, mid, seg_type, text in dirty_rows:
            db.execute("DELETE FROM wb_segment_fts WHERE rowid=?", (fts_rowid,))
            if seg_key is None or seg_type != "transcript.final":
                db.execute("DELETE FROM wb_segment_fts_state WHERE rowid=?", (fts_rowid,))
                continue
            if text:
                tokens = fts_segment_tokens(text)
                if tokens:
                    db.execute("INSERT INTO wb_segment_fts(rowid, seg_key, mid, tokens) VALUES (?,?,?,?)",
                               (fts_rowid, seg_key, mid, tokens))
            db.execute("UPDATE wb_segment_fts_state SET dirty=0 WHERE rowid=?", (fts_rowid,))
        return len(dirty_rows)

    def flush_dirty_segment_fts(self):
        with self.read_transaction() as db:
            if not db.execute("SELECT 1 FROM wb_segment_fts_state WHERE dirty=1 LIMIT 1").fetchone():
                return 0
        with self.transaction() as db:
            return self.sync_dirty_segment_fts(db)

    @staticmethod
    def run_storage_migration_v2(db):
        existing_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        dropped_ghost_tables = []
        for tbl in GHOST_REFERENCE_TABLES:
            if tbl in existing_tables:
                db.execute(f"DROP TABLE IF EXISTS {tbl}")
                dropped_ghost_tables.append(tbl)
                existing_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        stripped_questions = 0
        stripped_question_bytes = 0
        q_rows = db.execute(
            "SELECT id, data FROM records WHERE kind='wb_question' AND instr(data, '\"sources\"') > 0 AND instr(data, '\"text\"') > 0"
        ).fetchall()
        for qid, raw_q in q_rows:
            q = json.loads(raw_q)
            res = q.get("result")
            sources = res.get("sources") if isinstance(res, dict) else None
            if isinstance(sources, list) and any(isinstance(s, dict) and "text" in s for s in sources):
                q["result"] = {
                    **res,
                    "sources": [{k: v for k, v in s.items() if k != "text"} if isinstance(s, dict) else s for s in sources],
                }
                encoded_q = encode(q)
                stripped_questions += 1
                stripped_question_bytes += max(0, len(raw_q.encode("utf-8")) - len(encoded_q.encode("utf-8")))
                db.execute("UPDATE records SET data=? WHERE kind='wb_question' AND id=?", (encoded_q, qid))

        purged_cold_source_rows = db.execute("DELETE FROM records WHERE kind='wb_question_source_text'").rowcount

        split_meeting_summaries = 0
        for mid, raw_m in db.execute("SELECT id, data FROM records WHERE kind='wb_meeting'").fetchall():
            m = json.loads(raw_m)
            summary = m.get("summary")
            if isinstance(summary, dict) and "result" in summary:
                res = summary.pop("result")
                if res is not None:
                    res_hash = hashlib.sha256(encode(res).encode("utf-8")).hexdigest()
                    db.execute(
                        "INSERT INTO records VALUES ('wb_meeting_summary',?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                        (mid, encode({"meeting_id": mid, "result": res})),
                    )
                    summary["has_result"] = True
                    summary["result_hash"] = res_hash
                else:
                    db.execute("DELETE FROM records WHERE kind='wb_meeting_summary' AND id=?", (mid,))
                    summary["has_result"] = False
                    summary.pop("result_hash", None)
                db.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?", (encode(m), mid))
                split_meeting_summaries += 1

        db.execute(f"PRAGMA user_version={SCHEMA_USER_VERSION}")
        return {
            "dropped_ghost_tables": dropped_ghost_tables,
            "stripped_questions": stripped_questions,
            "stripped_question_bytes": stripped_question_bytes,
            "purged_cold_source_rows": max(0, purged_cold_source_rows),
            "split_meeting_summaries": split_meeting_summaries,
        }

    @staticmethod
    def optimize_segment_fts(db, *, incremental=False):
        if incremental:
            db.execute("INSERT INTO wb_segment_fts(wb_segment_fts, rank) VALUES('merge', -16)")
        else:
            db.execute("INSERT INTO wb_segment_fts(wb_segment_fts) VALUES('optimize')")

    def _chmod_files(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.chmod(0o600)

    @staticmethod
    def _sqlite_mmap_bytes():
        raw = (os.environ.get("VERA_SQLITE_MMAP_MB") or "").strip()
        if not raw:
            return 0
        try:
            return max(0, min(1024, int(raw))) * 1024 * 1024
        except ValueError:
            return 0

    @staticmethod
    def _read_auth_db_version(db):
        try:
            row = db.execute("SELECT version FROM wb_auth_meta WHERE singleton=1").fetchone()
            return int(row[0]) if row is not None else None
        except (sqlite3.DatabaseError, TypeError, ValueError, OverflowError):
            return None

    def add_invalidation_listener(self, callback):
        with self._version_lock:
            self._invalidation_listeners.append(callback)

    def add_close_hook(self, callback):
        with self._version_lock:
            self._close_hooks.append(callback)

    @staticmethod
    def _connection_data_version(db):
        try:
            row = db.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row else None
        except sqlite3.Error:
            return None

    def _close_probe_conn(self):
        probe = self._probe_conn
        self._probe_conn = None
        self._probe_conn_file_id = None
        if probe is not None:
            try:
                probe.close()
            except sqlite3.Error:
                pass

    def _database_file_id(self):
        st = os.stat(self.path)
        return st.st_dev, st.st_ino

    def _read_probe_data_version(self):
        try:
            current_file_id = self._database_file_id()
        except OSError:
            self._close_probe_conn()
            self._last_probe_dv = None
            return None
        if self._probe_conn is not None and self._probe_conn_file_id != current_file_id:
            self._close_probe_conn()
            self._last_probe_dv = None
            return None
        try:
            if self._probe_conn is None:
                conn = _ORIG_SQLITE_CONNECT(
                    self._existing_db_uri, uri=True, timeout=2, isolation_level=None, check_same_thread=False
                )
                try:
                    conn.execute("PRAGMA query_only=ON")
                    row = conn.execute("PRAGMA data_version").fetchone()
                    if self._database_file_id() != current_file_id:
                        conn.close()
                        self._last_probe_dv = None
                        return None
                except (OSError, sqlite3.Error):
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                    self._last_probe_dv = None
                    return None
                self._probe_conn = conn
                self._probe_conn_file_id = current_file_id
                return int(row[0]) if row else None
            row = self._probe_conn.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row else None
        except sqlite3.Error:
            self._close_probe_conn()
            self._last_probe_dv = None
            return None

    def sync_external_version(self):
        """Detect out-of-process SQLite commits via lightweight PRAGMA data_version."""
        with self._version_probe_lock:
            had_probe = self._probe_conn is not None
            old_file_id = self._probe_conn_file_id
            dv = self._read_probe_data_version()
            # Counter values from different connections are unrelated. If the
            # probe failed or was closed, invalidate both now and on reconnect.
            changed = dv is None or dv != self._last_probe_dv
            if dv is None and had_probe and self._probe_conn is None:
                try:
                    cur_id = self._database_file_id()
                except OSError:
                    cur_id = None
                if cur_id is not None and cur_id != old_file_id:
                    # Atomic inode swap detected: reopen probe immediately on the new
                    # inode while still treating this observation as an external change.
                    dv = self._read_probe_data_version()
            self._last_probe_dv = dv
            if changed:
                self.bump_write_version(external=True)
            return self.write_version

    def committed_dep_seq(self, scope):
        """Read committed wb_speaker_dep_seq and linearized external_version from the probe connection."""
        with self._version_probe_lock:
            self.sync_external_version()
            if self._probe_conn is None or self._last_probe_dv is None:
                return None
            try:
                row = self._probe_conn.execute(
                    "SELECT seq FROM wb_speaker_dep_seq WHERE scope=?",
                    (scope,),
                ).fetchone()
                return (int(row[0]) if row is not None else 0), self.external_version
            except sqlite3.Error:
                return None

    def bump_write_version(self, *, external=False):
        with self._version_lock:
            self.write_version += 1
            if external:
                self.external_version += 1
            listeners = tuple(self._invalidation_listeners)
        if external:
            # An old writer may have reopened the database without auth triggers.
            # Its commits cannot be vouched for by wb_auth_meta alone.
            self.bump_auth_version()
        for callback in listeners:
            try:
                callback(external)
            except Exception:
                logging.getLogger(__name__).exception("Store invalidation callback failed")
        # Old keys include the previous write version and can never be hit again.
        cache = getattr(self, "_minutes_query_cache", None)
        if cache is not None:
            if external:
                cache.clear()
            else:
                clear_volatile = getattr(cache, "clear_volatile", None)
                if clear_volatile is not None:
                    clear_volatile()
                else:
                    cache.clear()

    def bump_auth_version(self, db_version=None):
        with self._version_lock:
            self._auth_version += 1
            if db_version is not None:
                self._auth_db_version = db_version
            self._auth_cache_version = -1
            self._auth_cache.clear()
            self._member_acl_cache.clear()

    def _sync_auth_version(self):
        if sqlite3.connect is not _ORIG_SQLITE_CONNECT:
            return False
        db, poolable = self._acquire_conn(write=False)
        reusable = poolable
        try:
            dv = db.execute("PRAGMA data_version").fetchone()[0]
            with self._pool_lock:
                last_dv = self._read_conn_dv.get(id(db))
            if last_dv is not None and dv == last_dv:
                return True
            self.sync_external_version()
            db_auth_ver = self._read_auth_db_version(db)
            if db_auth_ver is None:
                # Do not mark the data version as checked until membership
                # changes are known. Fall back to a fresh authorization read.
                reusable = False
                self.bump_auth_version()
                return False
            with self._pool_lock:
                self._read_conn_dv[id(db)] = dv
            with self._version_lock:
                if db_auth_ver != self._auth_db_version:
                    self._auth_version += 1
                    self._auth_db_version = db_auth_ver
                    self._auth_cache_version = -1
                    self._auth_cache.clear()
                    self._member_acl_cache.clear()
            return True
        except sqlite3.Error:
            reusable = False
            self.bump_auth_version()
            return False
        finally:
            self._release_conn(db, write=False, reusable=reusable)

    def cached_member(self, member_id):
        if not self._sync_auth_version():
            return None
        with self._version_lock:
            if self._auth_cache_version == self._auth_version:
                member = self._member_acl_cache.get(member_id)
                if member is not None:
                    return dict(member)
        return None

    def close(self):
        # End any owner-authorized local vault watch before recycling DB handles.
        cleanup = getattr(self, "_obsidian_shutdown", None)
        if cleanup is not None and (stop := cleanup()) is not None:
            stop()
        with self._version_lock:
            close_hooks = tuple(self._close_hooks)
            self._close_hooks.clear()
        for hook in close_hooks:
            cb = hook() if isinstance(hook, weakref.ref) else hook
            if cb is not None:
                try:
                    cb()
                except Exception:
                    logging.getLogger(__name__).exception("Store close hook failed")
        minutes_cache = getattr(self, "_minutes_query_cache", None)
        if minutes_cache is not None:
            minutes_cache.clear()
        with self._version_probe_lock:
            probe = self._probe_conn
            self._probe_conn = None
            self._probe_conn_file_id = None
            self._last_probe_dv = None
        if probe is not None:
            try:
                probe.close()
            except sqlite3.Error:
                pass
        with self._pool_lock:
            conns = [*self._write_pool, *self._unfenced_read_pool, *self._fenced_read_pool, *self._held_connections]
            self._held_connections.clear()
            self._write_pool.clear()
            self._unfenced_read_pool.clear()
            self._fenced_read_pool.clear()
            self._read_conn_dv.clear()
        for db in conns:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _reclaim_connections(self):
        # A view can keep its cursor until its frame exits, just after END.
        # Return those connections through the normal cleanup path once all
        # handles are gone. Keep the others visible to explicit store.close().
        with self._pool_lock:
            ready = [(db, flags) for db, flags in self._held_connections.items() if not db.handles]
            for db, _ in ready:
                del self._held_connections[db]
        for db, (write, reusable, fenced) in ready:
            try:
                active = db.in_transaction
            except sqlite3.ProgrammingError:
                # The holder closed its connection before releasing the cursor.
                continue
            self._release_conn(db, write, reusable and not active, fenced=fenced)

    def _acquire_conn(self, write, *, fenced=False):
        if self._held_connections:
            self._reclaim_connections()
        patched_connect = sqlite3.connect is not _ORIG_SQLITE_CONNECT
        if not patched_connect:
            try:
                file_id = self._database_file_id()
            except OSError as exc:
                raise sqlite3.OperationalError("Workbench database is unavailable") from exc
            # A retired inode can still answer queries, including membership
            # checks. Never lend that handle to a new reader or writer.
            if self._probe_conn_file_id is not None and self._probe_conn_file_id != file_id:
                self.sync_external_version()
            retired = []
            with self._pool_lock:
                if write:
                    pool = self._write_pool
                elif fenced:
                    pool = self._fenced_read_pool
                else:
                    pool = self._unfenced_read_pool
                while pool and pool[-1].file_identity != file_id:
                    stale = pool.pop()
                    self._read_conn_dv.pop(id(stale), None)
                    retired.append(stale)
                pooled = pool.pop() if pool else None
            for stale in retired:
                stale.close()
            if pooled is not None:
                return pooled, True
        if patched_connect:
            db = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
        else:
            db = sqlite3.connect(
                self._existing_db_uri,
                uri=True,
                timeout=10,
                isolation_level=None,
                check_same_thread=False,
                cached_statements=SQLITE_CACHED_STATEMENTS,
                factory=_PooledConnection if write or fenced else _UnfencedReadConnection,
            )
        try:
            if isinstance(db, _PooledConnection):
                db.file_identity = self._database_file_id()
                if not patched_connect and db.file_identity != file_id:
                    raise sqlite3.OperationalError("Workbench database changed while opening")
                db.store_ref = weakref.ref(self)
                db.handles = weakref.WeakSet()
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")
            db.execute(f"PRAGMA mmap_size={self._sqlite_mmap_bytes()}")
            db.execute("PRAGMA temp_store=MEMORY")
            if write:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
            else:
                db.execute("PRAGMA query_only=ON")
                if not fenced:
                    if isinstance(db, _UnfencedReadConnection):
                        db._install_unfenced_authorizer()
                    else:
                        db.set_authorizer(_unfenced_read_authorizer)
        except BaseException:
            db.close()
            raise
        return db, not patched_connect

    def _release_conn(self, db, write, reusable=True, *, fenced=False):
        # An unfinished statement can pin a WAL snapshot past COMMIT or END,
        # even though in_transaction is false. Leave that connection with its
        # caller instead of pooling it or closing their still-readable cursor.
        if isinstance(db, _PooledConnection) and db.handles:
            with self._pool_lock:
                self._held_connections[db] = (write, reusable, fenced)
                if not write:
                    self._read_conn_dv.pop(id(db), None)
            return
        if isinstance(db, _PooledConnection) and db.writable_blob_opened:
            reusable = False
        if write:
            limit = SQLITE_WRITE_POOL_LIMIT
        elif fenced:
            limit = SQLITE_FENCED_READ_POOL_LIMIT
        else:
            limit = SQLITE_READ_POOL_LIMIT
        if write and reusable:
            try:
                if db.execute("PRAGMA secure_delete").fetchone()[0]:
                    db.execute("PRAGMA secure_delete=OFF")
            except sqlite3.Error:
                reusable = False
        elif not write and reusable:
            if fenced:
                if isinstance(db, _UnfencedReadConnection):
                    reusable = False
            else:
                if not (isinstance(db, _UnfencedReadConnection) and db._authorizer_locked):
                    reusable = False
        if reusable and sqlite3.connect is _ORIG_SQLITE_CONNECT:
            with self._pool_lock:
                if write:
                    pool = self._write_pool
                elif fenced:
                    pool = self._fenced_read_pool
                else:
                    pool = self._unfenced_read_pool
                if len(pool) < limit:
                    pool.append(db)
                    return
                if not write:
                    self._read_conn_dv.pop(id(db), None)
        elif not write:
            with self._pool_lock:
                self._read_conn_dv.pop(id(db), None)
        try:
            db.close()
        except sqlite3.Error:
            pass

    def notify_after_commit(self, db, callback):
        """Wake a local worker after its outbox row is visible on a new connection."""
        self._commit_notifications.setdefault(db, set()).add(callback)

    def snapshot_external_version(self, db, *, passive=False):
        """Return a cross-connection generation only for an unchanged snapshot."""
        tx = getattr(self._tx_local, "active", {}).get(db)
        if tx is None:
            return None
        with self._version_probe_lock:
            if passive:
                # A pending external commit makes the source cache ineligible.
                # Leave normal version publication to the writer or next sync.
                if self.write_version != tx[2]:
                    return None
                dv = self._read_probe_data_version()
                if dv is None or self._last_probe_dv is None:
                    # A failed probe or inode change needs a new baseline.
                    self.sync_external_version()
                    return None
                return self.external_version if dv == self._last_probe_dv else None
            return self.external_version if self.sync_external_version() == tx[2] else None

    def tx_cache_context(self, db):
        active = getattr(self._tx_local, "active", None)
        if not active or db not in active or getattr(db, "writable_blob_opened", False):
            return None
        is_read_only, before_changes, entry_wv, entry_files = active[db]
        if is_read_only and entry_files is None:
            return None
        return (is_read_only or db.total_changes == before_changes), entry_wv, entry_files

    @contextmanager
    def transaction(self):
        db, poolable = self._acquire_conn(write=True)
        reusable = poolable
        speaker_fence = getattr(self, "_speaker_restore_fence", None)
        minutes_fence = getattr(self, "_minutes_restore_fence", None)
        active_txs = getattr(self._tx_local, "active", None)
        if active_txs is None:
            active_txs = {}
            self._tx_local.active = active_txs
        try:
            before_changes = db.total_changes
            entry_wv = self.write_version
            db.execute("BEGIN IMMEDIATE")
            active_txs[db] = (False, before_changes, entry_wv, None)
            if speaker_fence is not None:
                speaker_fence.begin(db)
            if minutes_fence is not None:
                minutes_fence.begin(db)
            yield db
            if speaker_fence is not None:
                speaker_fence.seal(db)
            changes = db.total_changes - before_changes
            after_auth_db_ver = self._read_auth_db_version(db) if changes else None

            def commit():
                # Serialize the probe across COMMIT. The writer's *own* data
                # version detects another connection committing before we can
                # record our post-commit probe. Never compare different handles.
                with self._version_probe_lock:
                    if isinstance(db, _PooledConnection) and db.file_identity != self._database_file_id():
                        raise LiveError("数据库已更换，请刷新后重试", 409)
                    before = self._read_probe_data_version()
                    external = before is None or before != self._last_probe_dv
                    writer_dv = self._connection_data_version(db) if changes else None
                    db.execute("COMMIT")
                    if changes:
                        after = self._read_probe_data_version()
                        external |= (after is None or writer_dv is None
                                     or self._connection_data_version(db) != writer_dv)
                        self._last_probe_dv = after
                    else:
                        self._last_probe_dv = before
                    if changes or external:
                        self.bump_write_version(external=external)
                    if changes and (after_auth_db_ver is None or after_auth_db_ver != self._auth_db_version):
                        self.bump_auth_version(after_auth_db_ver)

            if minutes_fence is None:
                commit()
            else:
                with minutes_fence.committing(db):
                    commit()
        except BaseException:
            try:
                if db.in_transaction:
                    db.execute("ROLLBACK")
            except sqlite3.Error:
                reusable = False
            raise
        finally:
            notifications = self._commit_notifications.pop(db, ())
            active_txs.pop(db, None)
            if speaker_fence is not None:
                speaker_fence.end(db)
            if minutes_fence is not None:
                minutes_fence.end(db)
            if reusable and db.in_transaction:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    reusable = False
            self._release_conn(db, write=True, reusable=reusable)
        # Exceptions (including a failed COMMIT) skip this block. A failed
        # wakeup cannot turn an already committed save into an apparent failure.
        for notify in notifications:
            try:
                notify()
            except Exception as exc:
                logging.getLogger(__name__).warning("Worker wakeup failed: %s", type(exc).__name__)

    @contextmanager
    def read_transaction(self, *, fenced=False):
        db, poolable = self._acquire_conn(write=False, fenced=fenced)
        reusable = poolable
        minutes_fence = getattr(self, "_minutes_restore_fence", None)
        active_txs = getattr(self._tx_local, "active", None)
        if active_txs is None:
            active_txs = {}
            self._tx_local.active = active_txs
        try:
            entry_wv = self.write_version
            # Capture before the first read. An older pinned snapshot must never
            # fill a cache entry under another process's newer on-disk version.
            entry_files = database_files_signature(self._resolved_path) if fenced else None
            db.execute("BEGIN DEFERRED")
            active_txs[db] = (True, 0, entry_wv, entry_files)
            if minutes_fence is not None:
                if fenced:
                    minutes_fence.begin_read(db)
                else:
                    minutes_fence.mark_unfenced_read(db)
            yield db
        finally:
            active_txs.pop(db, None)
            if minutes_fence is not None:
                minutes_fence.end_read(db)
            try:
                if db.in_transaction:
                    db.execute("END")
            except sqlite3.Error:
                reusable = False
            self._release_conn(db, write=False, reusable=reusable, fenced=fenced)

    @staticmethod
    def _guard_unfenced_kind(db, kind):
        if type(kind) is str and len(kind) < 12:
            return
        if isinstance(db, (_UnfencedReadConnection, _UnfencedReadCursor)) and _is_forbidden_obsidian_kind(kind):
            raise sqlite3.DatabaseError(_UNFENCED_OBSIDIAN_DENY_MSG)

    @staticmethod
    def _get(db, kind, key):
        LiveStore._guard_unfenced_kind(db, kind)
        r = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
        require(r is not None, "对象不存在", 404)
        return json.loads(r[0])

    @staticmethod
    def _put(db, kind, key, data):
        db.execute("INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data", (kind, key, encode(data)))

    @staticmethod
    def _all(db, kind):
        LiveStore._guard_unfenced_kind(db, kind)
        return [json.loads(r[0]) for r in db.execute("SELECT data FROM records WHERE kind=?", (kind,))]

    @staticmethod
    def _all_by_meeting(db, kind, mid):
        LiveStore._guard_unfenced_kind(db, kind)
        if kind == "wb_segment":
            return [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?",
                (mid + ":", mid + ";"),
            )]
        if kind in {"wb_question", "wb_document", "wb_detection_task", "wb_detection_action"}:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM records WHERE kind=? AND json_extract(data, '$.meeting_id')=?",
                (kind, mid),
            )]
        return [v for v in LiveStore._all(db, kind) if v.get("meeting_id") == mid]

    def authenticate(self, token):
        require(isinstance(token, str) and 8 <= len(token) <= 512, "请先使用成员访问码登录", 401)
        key = hashlib.sha256(token.encode()).hexdigest()
        cache_usable = self._sync_auth_version()
        ver = self._auth_version
        if cache_usable:
            with self._version_lock:
                if self._auth_cache_version == ver and key in self._auth_cache:
                    return dict(self._auth_cache[key])
        with self.read_transaction() as db:
            row = db.execute("SELECT data FROM records WHERE kind='credential' AND id=?", (key,)).fetchone()
            require(row, "访问码无效或已撤销", 401)
            member = self._get(db, "member", json.loads(row[0])["member_id"])
            require(member["enabled"], "成员身份已停用", 401)
            db_auth_ver = self._read_auth_db_version(db)
            if cache_usable and db_auth_ver is not None:
                with self._version_lock:
                    if ver == self._auth_version and db_auth_ver == self._auth_db_version:
                        if self._auth_cache_version != ver:
                            self._auth_cache.clear()
                            self._member_acl_cache.clear()
                            self._auth_cache_version = ver
                        self._auth_cache[key] = dict(member)
                        self._member_acl_cache[member["id"]] = dict(member)
            return member

    def _acl(self, db, principal, project_id, roles=None):
        # Re-read even for a worker that authenticated before a long model call.
        current = self._get(db, "member", principal["id"])
        require(current["enabled"] and current["project_id"] == project_id)
        require(roles is None or current["role"] in roles)
        return current

    def seed(self, title="ZSJH 接入路线评审", fixture=False, synthetic=False):
        with self.transaction() as db:
            project_id, artifact_id = uid("project"), uid("table")
            data_scope = "synthetic" if fixture or synthetic else "real"
            self._put(db, "project", project_id, {"id": project_id, "title": title, "artifact_id": artifact_id, "data_scope": data_scope})
            credentials = []
            for name, role in (("主持人", "owner"), ("参会者乙", "member"), ("参会者丙", "member"), ("ZSJH", "agent")):
                member_id = uid("member")
                token = ("fixture-" + role + "-" + str(len(credentials))) if fixture else secrets.token_urlsafe(32)
                member = {"id": member_id, "name": name, "role": role, "project_id": project_id, "enabled": True}
                self._put(db, "member", member_id, member)
                self._put(db, "credential", hashlib.sha256(token.encode()).hexdigest(), {"member_id": member_id})
                credentials.append({**member, "token": token})
            rows = []
            for row_id, name in (("option-a", "方案 A · 可控会议房"), ("option-b", "方案 B · 日常会议平台")):
                rows.append({"id": row_id, "fields": {f: {"value": name if f == "name" else "", "version": 0, "confirmed": False, "evidence_refs": []} for f in FIELDS}})
            self._put(db, "artifact", artifact_id, {"id": artifact_id, "project_id": project_id, "data_scope": data_scope, "cursor": 0, "rows": rows})
            return {"project_id": project_id, "artifact_id": artifact_id, "members": credentials}

    def home(self, principal):
        with self.read_transaction() as db:
            self._acl(db, principal, principal["project_id"])
            project = self._get(db, "project", principal["project_id"])
            meetings = [m for m in self._all(db, "meeting") if m["project_id"] == project["id"]]
            members = [m for m in self._all(db, "member") if m["project_id"] == project["id"]]
            return {"member": principal, "project": project, "meetings": meetings, "members": members}

    def create_meeting(self, principal, value):
        with self.transaction() as db:
            self._acl(db, principal, value.project_id, {"owner"})
            artifact = self._get(db, "artifact", value.artifact_id)
            require(artifact["project_id"] == value.project_id)
            require(value.data_scope != "synthetic" or artifact.get("data_scope") == "synthetic", "合成模型测试请使用独立合成项目，避免发送原项目内容", 409)
            mid = uid("meeting")
            meeting = {"id": mid, "project_id": value.project_id, "artifact_id": value.artifact_id,
                       "title": value.title, "responsibility": value.responsibility, "data_scope": value.data_scope, "state": "active", "muted": False,
                       "generation": 1, "playback_generation": 1, "seq": 0, "semantic_seq": 0,
                       "cursor": 0, "members": {}, "agent_lease": None, "media": {"status": "disconnected"}}
            self._put(db, "meeting", mid, meeting)
            return meeting

    def meeting(self, principal, mid):
        with self.read_transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"])
            return m

    def join(self, principal, mid, consent):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            actor = self._acl(db, principal, m["project_id"], {"owner", "member"})
            require(m["state"] != "ended", "会议已结束", 409)
            m["members"][actor["id"]] = {"consent": consent, "present": True, "name": actor["name"]}
            if not consent:
                self._pause(db, m)
            self._append(db, m, uid("join"), "participant.consent", actor["id"], {"consent": consent})
            self._put(db, "meeting", mid, m)
            return m

    @staticmethod
    def ready(m):
        present = [v for v in m["members"].values() if v["present"]]
        return m["state"] == "active" and bool(present) and all(v["consent"] for v in present)

    def _append(self, db, m, source, kind, actor, payload, semantic=False):
        m["seq"] += 1
        event = {"id": m["id"] + ":" + str(m["seq"]), "seq": m["seq"], "meeting_id": m["id"],
                 "source_event_id": source, "type": kind, "actor_ref": actor,
                 "received_at": time.time(), "payload": payload}
        if semantic:
            m["semantic_seq"] = m["seq"]
        db.execute("INSERT INTO events VALUES(?,?,?,?)", (m["id"], m["seq"], source, encode(event)))
        return event

    def events(self, principal, mid, after=0):
        with self.read_transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"])
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM events WHERE meeting=? AND seq>? ORDER BY seq LIMIT 200", (mid, after))]

    def event(self, principal, mid, seq):
        with self.read_transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"])
            row = db.execute("SELECT data FROM events WHERE meeting=? AND seq=?", (mid, seq)).fetchone()
            require(row is not None, "来源不存在或已删除", 404)
            return json.loads(row[0])

    def append_event(self, principal, mid, value, internal=False):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            actor = self._acl(db, principal, m["project_id"], {"agent"} if internal else {"owner", "member"})
            require(internal or value.type in {"transcript.final"}, "此事件只能由媒体服务提交")
            speaker = value.speaker_id if internal else actor["id"]
            canonical = value.model_dump()
            canonical["speaker_id"] = speaker
            source = actor["id"] + ":" + value.source_event_id
            previous = db.execute("SELECT data FROM events WHERE meeting=? AND source=?", (mid, source)).fetchone()
            if previous:
                e = json.loads(previous[0])
                require(e["payload"] == canonical, "同一事件 ID 的内容不同", 409)
                return e
            require(m["state"] != "ended", "会议已结束", 409)
            if value.type.startswith("transcript."):
                require(self.ready(m), "收听尚未获准或已暂停", 409)
                require(not internal or value.generation == m["generation"], "音频识别结果来自旧的参与状态", 409)
                require(speaker in m["members"] and m["members"][speaker]["consent"] and m["members"][speaker]["present"], "说话人尚未签入并同意", 403)
                require(value.segment_id and value.text.strip(), "转写需包含段落 ID 与文本", 400)
                older = [json.loads(r[0]) for r in db.execute("SELECT data FROM events WHERE meeting=? ORDER BY seq DESC", (mid,))]
                revisions = [e for e in older if e["type"] == "transcript.final" and e["payload"].get("segment_id") == value.segment_id and e["actor_ref"] == speaker]
                require(not revisions or value.revision > max(e["payload"]["revision"] for e in revisions), "转写修订版本过期", 409)
            elif value.type == "participant.left":
                if speaker in m["members"]:
                    m["members"][speaker]["present"] = False
            elif value.type == "participant.joined":
                if speaker not in m["members"] or not m["members"][speaker]["consent"]:
                    self._pause(db, m)
                else:
                    m["members"][speaker]["present"] = True
            elif value.type == "media.status":
                m["media"] = {"status": value.text, "updated_at": time.time()}
            e = self._append(db, m, source, value.type, speaker or actor["id"], canonical, value.type == "transcript.final")
            self._put(db, "meeting", mid, m)
            return e

    def _pause(self, db, m, ended=False):
        m["state"] = "ended" if ended else "paused"
        m["generation"] += 1
        m["playback_generation"] += 1
        m["cursor"] = m["semantic_seq"]
        m["agent_lease"] = None
        for task in self._all(db, "task"):
            if task["meeting_id"] == m["id"] and task["state"] in {"queued", "running"}:
                task.update(state="paused", generation=task["generation"] + 1, lease=None)
                self._put(db, "task", task["id"], task)

    def control(self, principal, mid, action):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            actor = self._acl(db, principal, m["project_id"], {"owner", "member"} if action == "interrupt" else {"owner"})
            require(m["state"] != "ended", "会议已结束", 409)
            if action in {"pause", "end"}:
                self._pause(db, m, action == "end")
            elif action == "resume":
                require(all(v["consent"] for v in m["members"].values() if v["present"]), "仍有参会者未同意", 409)
                m.update(state="active", cursor=m["semantic_seq"], agent_lease=None)
                m["generation"] += 1
            elif action in {"mute", "unmute"}:
                m["muted"] = action == "mute"
                m["playback_generation"] += 1
            elif action == "interrupt":
                m["playback_generation"] += 1
            self._append(db, m, uid("control"), "meeting.control", actor["id"], {"action": action})
            self._put(db, "meeting", mid, m)
            return m

    def artifact(self, principal, project_id, aid):
        with self.transaction() as db:
            self._acl(db, principal, project_id)
            a = self._get(db, "artifact", aid)
            require(a["project_id"] == project_id)
            return a

    def media_interrupt(self, principal, mid):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"], {"agent"})
            m["playback_generation"] += 1
            self._append(db, m, uid("barge"), "media.interrupt", principal["id"], {})
            self._put(db, "meeting", mid, m)
            return m

    def responsibility(self, principal, mid, text, expected_generation):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "ended" and m["generation"] == expected_generation, "会议状态已变化，请重新读取", 409)
            state = m["state"]
            self._pause(db, m)
            m.update(state=state, responsibility=text)
            self._append(db, m, uid("role"), "responsibility.changed", principal["id"], {"text": text})
            self._put(db, "meeting", mid, m)
            return m

    def operations(self, principal, project_id, aid, after=0):
        self.artifact(principal, project_id, aid)
        with self.transaction() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM ops WHERE artifact=? AND seq>? ORDER BY seq LIMIT 200", (aid, after))]

    def _evidence(self, db, m, refs):
        for ref in refs:
            row = db.execute(
                "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.id')=? "
                "AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')",
                (m["id"], ref),
            ).fetchone()
            if row is None:
                # Error-path fallback preserves exact 400 error wording when a caller cites
                # an interim or audio.level event instead of a nonexistent event id.
                row = db.execute(
                    "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.id')=?",
                    (m["id"], ref),
                ).fetchone()
            require(row, "引用的证据不属于此会议", 400)
            event = json.loads(row[0])
            require(event["type"] in {"transcript.final", "research.result"}, "引用不是最终发言或研究结果", 400)
            require(not event["payload"].get("redacted"), "引用的来源已按保存期限删除", 409)
            if event["type"] == "transcript.final":
                newer = db.execute(
                    "SELECT 1 FROM events WHERE meeting=? AND seq>? "
                    "AND json_extract(data, '$.type')='transcript.final' "
                    "AND json_extract(data, '$.actor_ref')=? "
                    "AND json_extract(data, '$.payload.segment_id')=? LIMIT 1",
                    (m["id"], event["seq"], event["actor_ref"], event["payload"]["segment_id"]),
                ).fetchone()
                require(not newer, "引用的发言已被更正", 409)
            else:
                require(event["payload"].get("state") == "completed", "引用的研究结果已过期", 409)

    def _apply(self, db, actor, a, op, m=None):
        payload = {**op.model_dump(), "actor": actor["id"]}
        dg = hashlib.sha256(encode(payload).encode()).hexdigest()
        old = db.execute("SELECT digest,data FROM ops WHERE artifact=? AND op_id=?", (a["id"], op.op_id)).fetchone()
        if old:
            require(old["digest"] == dg, "同一操作 ID 的内容或发起人不同", 409)
            return json.loads(old["data"])
        row = next((r for r in a["rows"] if r["id"] == op.row_id), None)
        require(row, "目标行不存在", 404)
        current = row["fields"][op.field]
        require(current["version"] == op.expected_field_version, "字段已被其他人修改，请重新读取", 409, current=current)
        if actor["role"] == "agent":
            require(m is not None and self.ready(m), "AI 当前不能修改", 409)
            require(op.kind == "set_draft_field", "AI 不能确认决定或撤销他人修改")
            require(op.evidence_refs, "AI 修改必须附来源", 400)
            require(not current["confirmed"], "已确认的决定须由负责人更正", 409)
        if op.evidence_refs:
            require(m, "证据操作必须关联来源会议", 400)
            self._evidence(db, m, op.evidence_refs)
        if op.kind == "confirm_decision":
            require(actor["role"] == "owner" and op.field == "decision", "只有负责人可以确认决定")
        if current["confirmed"]:
            require(actor["role"] == "owner", "只有负责人可以更正已确认决定")
        value = op.value
        confirmed = op.kind == "confirm_decision"
        refs = op.evidence_refs
        if op.kind == "undo":
            undo = db.execute("SELECT data FROM ops WHERE artifact=? AND op_id=?", (a["id"], op.undo_op_id)).fetchone()
            require(undo, "要撤销的操作不存在", 404)
            undo = json.loads(undo[0])
            require(actor["role"] == "owner" or undo["actor"] == actor["id"], "只能撤销自己的修改")
            require(undo["row_id"] == op.row_id and undo["field"] == op.field and undo["after"]["version"] == current["version"], "目标字段已有后续改动，不能直接撤销", 409)
            value = undo["before"]["value"]
            confirmed = undo["before"]["confirmed"]
            refs = undo["before"]["evidence_refs"]
            require(not confirmed or actor["role"] == "owner", "恢复已确认决定需要负责人权限")
        after = {"value": value, "version": current["version"] + 1, "confirmed": confirmed, "evidence_refs": refs}
        a["cursor"] += 1
        receipt = {**op.model_dump(), "actor": actor["id"], "actor_name": actor["name"], "seq": a["cursor"], "before": current, "after": after, "committed_at": time.time()}
        row["fields"][op.field] = after
        db.execute("INSERT INTO ops VALUES(?,?,?,?,?)", (a["id"], a["cursor"], op.op_id, dg, encode(receipt)))
        self._put(db, "artifact", a["id"], a)
        return receipt

    def apply(self, principal, project_id, aid, op):
        with self.transaction() as db:
            actor = self._acl(db, principal, project_id, {"owner", "member"})
            a = self._get(db, "artifact", aid)
            require(a["project_id"] == project_id)
            m = self._get(db, "meeting", op.meeting_id) if op.meeting_id else None
            require(m is None or m["project_id"] == project_id)
            existed = db.execute("SELECT 1 FROM ops WHERE artifact=? AND op_id=?", (aid, op.op_id)).fetchone()
            result = self._apply(db, actor, a, op, m)
            if m and not existed:
                self._append(db, m, uid("op"), "artifact.changed", actor["id"], {"artifact_id": aid, "op_id": op.op_id})
                self._put(db, "meeting", m["id"], m)
            return result

    def claim_agent(self, principal, mid, lease_seconds=120):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"], {"agent"})
            if not self.ready(m) or m["semantic_seq"] <= m["cursor"]:
                return None
            lease = m["agent_lease"]
            if lease and lease["expires"] > time.time():
                return None
            a = self._get(db, "artifact", m["artifact_id"])
            lease = {"id": uid("lease"), "expires": time.time() + lease_seconds, "generation": m["generation"], "basis_seq": m["semantic_seq"], "artifact_cursor": a["cursor"], "playback_generation": m["playback_generation"]}
            m["agent_lease"] = lease
            self._put(db, "meeting", mid, m)
            ev = [json.loads(r[0]) for r in db.execute("SELECT data FROM events WHERE meeting=? AND seq<=? ORDER BY seq DESC LIMIT 120", (mid, lease["basis_seq"]))][::-1]
            # A final revision replaces its earlier version only in model context.
            latest = {}
            for e in ev:
                if e["type"] == "transcript.final":
                    latest[(e["actor_ref"], e["payload"]["segment_id"])] = e
            ev = [e for e in ev if e["type"] != "transcript.final" or latest[(e["actor_ref"], e["payload"]["segment_id"])]["id"] == e["id"]]
            ev = [e for e in ev if not e["payload"].get("redacted")]
            tasks = [t for t in self._all(db, "task") if t["project_id"] == m["project_id"]][-20:]
            return {"lease": lease, "meeting": m, "artifact": a, "events": ev, "tasks": tasks,
                    "context_window": {"first_seq": ev[0]["seq"] if ev else None, "last_seq": lease["basis_seq"], "bounded": True}}

    def commit_agent(self, principal, mid, lease_id, plan):
        from live.contracts import AgentPlan, Operation
        plan = AgentPlan.model_validate(plan)
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            actor = self._acl(db, principal, m["project_id"], {"agent"})
            lease = m["agent_lease"]
            require(self.ready(m) and lease and lease["id"] == lease_id and lease["expires"] >= time.time() and lease["generation"] == m["generation"] and lease["basis_seq"] == m["semantic_seq"], "这次推理已过期", 409)
            a = self._get(db, "artifact", m["artifact_id"])
            require(a["cursor"] == lease["artifact_cursor"], "表格已变化，请重新读取", 409)
            output = []
            for i, action in enumerate(plan.actions):
                if action.kind == "set_draft_field":
                    row = next((r for r in a["rows"] if r["id"] == action.row_id), None)
                    require(row, "目标行不存在", 404)
                    op = Operation(op_id=lease_id + "-" + str(i), row_id=action.row_id, field=action.field, value=action.value, evidence_refs=action.evidence_refs, meeting_id=mid, expected_field_version=row["fields"][action.field]["version"])
                    output.append(self._apply(db, actor, a, op, m))
                elif action.kind == "research":
                    output.append(self._queue_task(db, m, a, action))
                elif not m["muted"] and m["playback_generation"] == lease["playback_generation"]:
                    self._append(db, m, uid("say"), "agent.speech", actor["id"], {"text": action.value, "playback_id": uid("speech"), "generation": m["playback_generation"], "expires": time.time() + 20})
            m["cursor"] = lease["basis_seq"]
            m["agent_lease"] = None
            self._append(db, m, uid("run"), "agent.completed", actor["id"], {"actions": len(output), "basis_seq": lease["basis_seq"]})
            self._put(db, "meeting", mid, m)
            return output

    def fail_agent(self, principal, mid, lease_id, reason="model_unavailable"):
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"], {"agent"})
            if m["agent_lease"] and m["agent_lease"]["id"] == lease_id:
                if reason != "stale_context":
                    m["cursor"] = m["agent_lease"]["basis_seq"]
                m["agent_lease"] = None
                self._append(db, m, uid("failure"), "agent.failed", principal["id"], {"reason": reason})
                self._put(db, "meeting", mid, m)

    def _queue_task(self, db, m, a, action):
        require(any(r["id"] == action.row_id for r in a["rows"]), "研究目标不存在", 400)
        self._evidence(db, m, action.evidence_refs)
        require(len(action.value) <= 600 and action.value.strip(), "查证关键词应简短", 400)
        row = next(r for r in a["rows"] if r["id"] == action.row_id)
        for t in self._all(db, "task"):
            if t["project_id"] == m["project_id"] and t["row_id"] == action.row_id and t["query"] == action.value:
                same_basis = all(row["fields"][f]["version"] == v for f, v in t.get("basis_fields", {}).items() if f != "evidence")
                if t["state"] in {"queued", "running"} or (t["state"] == "completed" and same_basis):
                    return t
        t = {"id": uid("task"), "project_id": m["project_id"], "meeting_id": m["id"], "artifact_id": a["id"], "row_id": action.row_id, "query": action.value, "evidence_refs": action.evidence_refs, "basis_version": row["fields"]["evidence"]["version"], "basis_fields": {f: cell["version"] for f, cell in row["fields"].items()}, "meeting_generation": m["generation"], "generation": 1, "state": "queued", "lease": None, "result": None}
        self._put(db, "task", t["id"], t)
        return t

    def tasks(self, principal):
        with self.transaction() as db:
            self._acl(db, principal, principal["project_id"])
            return [t for t in self._all(db, "task") if t["project_id"] == principal["project_id"]]

    def cancel_task(self, principal, tid):
        with self.transaction() as db:
            t = self._get(db, "task", tid)
            self._acl(db, principal, t["project_id"], {"owner", "member"})
            t.update(state="cancelled", generation=t["generation"] + 1, lease=None)
            self._put(db, "task", tid, t)
            return t

    def resume_task(self, principal, tid, mid):
        with self.transaction() as db:
            t = self._get(db, "task", tid)
            self._acl(db, principal, t["project_id"], {"owner"})
            m = self._get(db, "meeting", mid)
            require(m["project_id"] == t["project_id"] and m["artifact_id"] == t["artifact_id"] and self.ready(m), "请先选择同一项目并签入可参与的会议", 409)
            require(t["state"] == "paused", "只有已暂停的任务可以续办", 409)
            source = self._get(db, "meeting", t.get("source_meeting_id", t["meeting_id"]))
            self._evidence(db, source, t["evidence_refs"])
            a = self._get(db, "artifact", t["artifact_id"])
            row = next(r for r in a["rows"] if r["id"] == t["row_id"])
            require(all(row["fields"][f]["version"] == version for f, version in t.get("basis_fields", {"evidence": t["basis_version"]}).items()), "目标行已有修改，请基于新内容重新建任务", 409)
            # Preserve original provenance; the current meeting governs this execution.
            t.setdefault("source_meeting_id", t["meeting_id"])
            t.update(meeting_id=mid, meeting_generation=m["generation"], generation=t["generation"] + 1, state="queued", lease=None)
            self._put(db, "task", tid, t)
            return t

    def claim_task(self, principal):
        with self.transaction() as db:
            self._acl(db, principal, principal["project_id"], {"agent"})
            for t in self._all(db, "task"):
                if t["project_id"] != principal["project_id"]:
                    continue
                m = self._get(db, "meeting", t["meeting_id"])
                if not self.ready(m) or t["meeting_generation"] != m["generation"]:
                    continue
                if t["state"] == "queued" or (t["state"] == "running" and t["lease"]["expires"] < time.time()):
                    t.update(state="running", lease={"id": uid("research-lease"), "expires": time.time() + 45})
                    self._put(db, "task", t["id"], t)
                    return t
            return None

    def finish_task(self, principal, tid, lease_id, result):
        require(isinstance(result, dict) and result.get("state") in {"verified", "unverified", "failed"}, "无效研究结果", 400)
        require(len(encode(result)) <= 20000, "研究结果过大", 400)
        with self.transaction() as db:
            t = self._get(db, "task", tid)
            self._acl(db, principal, t["project_id"], {"agent"})
            m = self._get(db, "meeting", t["meeting_id"])
            require(t["state"] == "running" and t["lease"]["id"] == lease_id and t["lease"]["expires"] >= time.time() and self.ready(m) and t["meeting_generation"] == m["generation"], "任务已取消、暂停或过期", 409)
            a = self._get(db, "artifact", t["artifact_id"])
            row = next(r for r in a["rows"] if r["id"] == t["row_id"])
            t.update(state="completed", result=result, lease=None)
            basis = t.get("basis_fields", {"evidence": t["basis_version"]})
            if any(row["fields"][f]["version"] != v for f, v in basis.items()):
                t["state"] = "superseded"
            try:
                source = self._get(db, "meeting", t.get("source_meeting_id", t["meeting_id"]))
                self._evidence(db, source, t["evidence_refs"])
            except LiveError:
                t["state"] = "superseded"
            e = self._append(db, m, uid("result"), "research.result", principal["id"], {"task_id": tid, "row_id": t["row_id"], "state": t["state"], "result": result}, semantic=t["state"] == "completed")
            # Result stays attached to the originating row/task, even after topic changes.
            if t["state"] == "completed":
                from live.contracts import Operation
                op = Operation(op_id="result-" + tid, row_id=t["row_id"], field="evidence", expected_field_version=t["basis_version"], value=str(result.get("summary", "未核实"))[:8000], evidence_refs=[e["id"]], meeting_id=m["id"])
                self._apply(db, principal, a, op, m)
            self._put(db, "task", tid, t)
            self._put(db, "meeting", m["id"], m)
            return t

    def playback(self, principal, mid, event_id, status):
        """At most one media process claims an output. Unknown playout is never replayed."""
        require(status in {"claimed", "sent", "interrupted", "failed"}, "无效播放状态", 400)
        with self.transaction() as db:
            m = self._get(db, "meeting", mid)
            self._acl(db, principal, m["project_id"], {"agent"})
            row = db.execute("SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.id')=?", (mid, event_id)).fetchone()
            require(row is not None, "播报不存在", 404)
            e = json.loads(row[0])
            require(e["type"] == "agent.speech", "此事件不是播报", 400)
            key = e["payload"]["playback_id"]
            old = db.execute("SELECT data FROM records WHERE kind='playback' AND id=?", (key,)).fetchone()
            if status == "claimed":
                require(not old, "播报已领取；结果未知时不自动重播", 409)
                require(self.ready(m) and not m["muted"] and e["payload"]["generation"] == m["playback_generation"] and e["payload"]["expires"] > time.time(), "播报已过期", 409)
            else:
                require(old and json.loads(old[0])["status"] == "claimed", "播报没有有效领取状态", 409)
            receipt = {"playback_id": key, "event_id": event_id, "status": status, "updated_at": time.time()}
            self._put(db, "playback", key, receipt)
            self._append(db, m, uid("playback"), "playback.status", principal["id"], receipt)
            self._put(db, "meeting", mid, m)
            return receipt
