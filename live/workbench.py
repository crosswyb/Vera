"""V2 meeting research. One question owns its execution state and document.

The existing authenticated SQLite store remains the only writer. Research and
model calls run outside these transactions; version/generation fences decide
whether a returned result is still relevant.
"""

import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime
from urllib.parse import urlencode
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import count
from pathlib import Path

from pydantic import ValidationError

from live.artifact_writer import digest, render_document
from live.business_memory import BusinessMemory
from live.claim_audit import (
    CLAIM_AUDIT_RECORD,
    hydrate_claim_audit_document,
    is_explicit_delegation_text,
    recompute_audit_counts,
    route_to_evidence_need,
    slice_listen_delegation_segments,
)
from live.meeting_archive import (
    MAX_SUMMARY_TERM_CORRECTIONS, MeetingArchive, SUMMARY_REVISION_RECORD,
    _bounded_term_diff_pair, _grant_version, _revoke_unconsumed_end_grant,
    _summary_refs_current, _write_end_grant, distinct_utterances, final_segments,
    transcript_fingerprint,
)
from live.meeting_references import MeetingReferences, has_local_material, remove_materials
from live.meeting_storage import MeetingStorage
from live.recording_archive import same_persisted_dir_inode, transcript_playback
from live.memory_preferences import MemoryPreferences
from live.original_evidence import target_for, target_key, with_original_evidence
from live.output_validation import failure_message, output_presentation
from live.failure_diagnostics import historical_question_details, read_historical_ledger, request_details
from live.source_reader import is_grounded_explanation, is_internal_team_evaluation, is_open_methodology_comparison, needs_internal_records, relevance_terms, restricted_meeting_context, restrict_public_query, validate_result
from live.feishu_receipts import fence_deleted_meeting
from live.feishu_sync import project_home_confirmation, project_meeting_pending
from live.detection_recovery import DetectionRecovery
from live.speech_settings import LOCAL_SPEECH_PROVIDERS
from live.speech_workbench import SpeechWorkbench, capture_released
from live.transcript_reading_archive import (
    LIVE_RECORDING_TAIL_SECONDS, LIVE_TRANSCRIPT_TAIL_SECONDS,
    StageBusy, archive_slot, enroll_reading, invalidate_reading, prepare_file, public_reading)
from live.store import (
    LiveError,
    WB_MEETING_AUDIT_ACTIVE_WHERE,
    WB_MEETING_COORD_ACTIVE_WHERE,
    WB_MEETING_MERGED_ACTIVE_WHERE,
    WB_MEETING_NESTED_PATH_WHERE,
    WB_MEETING_RECOVER_EXTRA_WHERE,
    WB_MEETING_SUMMARY_ACTIVE_WHERE,
    WB_SEG_DUAL_PASS_WHERE,
    WB_SEG_REORDERED_MID_EXPR,
    _FTS_ASCII_WORD_RE,
    _FTS_CJK_RUN_RE,
    database_files_signature,
    encode,
    match_if_none_match,
    require,
    uid,
)
from live.transcript_revision import compare_transcripts
from live.workbench_contracts import (
    AudioEvent,
    MeetingPermissions,
    MeetingTimeUpdate,
    has_consent_receipt,
    resolve_meeting_time,
)


ACTIVE = {"queued", "running"}
UNSTARTED = {"candidate", "queued", "backlog", "needs_query"}
RESEARCH_MEETING_STATES = {"active", "ended"}
DELETION_FENCED_STATES = {"deleting", "delete_failed"}
SCHEDULE_V2_KIND = "wb_schedule_v2"
SCHEDULE_V2_STREAKS = ("realtime_p1_streak", "bg_p1_streak", "realtime_auto_streak")
COORDINATOR_CONTEXT_SEGMENTS = 6
COORDINATOR_MIN_CONTEXT_CHARACTERS = 450
COORDINATOR_MAX_CONTEXT_SEGMENTS = 18
COORDINATOR_CONTEXT_CHARACTERS = 3000
COORDINATOR_RETRY_DELAYS = (2, 5, 15)
COORDINATOR_BATCH_SEGMENTS = 4
COORDINATOR_REALTIME_BATCH_SEGMENTS = 10
COORDINATOR_CATCHUP_SEGMENTS = 16
COORDINATOR_SENTENCE_MIN_CHARACTERS = 28
COORDINATOR_UNPUNCT_MIN_CHARACTERS = 55
IMPORT_BATCH_CHARACTERS = 4000
IMPORT_MIN_CHARACTERS = 3000
IMPORT_MAX_SEGMENTS = 256
TRANSCRIPT_PAGE_SIZE = 120
TRANSCRIPT_GAP_BACKFILL_LIMIT = TRANSCRIPT_PAGE_SIZE * 10
MAX_ACTIVE_INDEX_SNAPSHOTS = 4
_INDEX_SNAPSHOT_NAME_RE = re.compile(r"index-\d{8,}\.md")
_SENTENCE_END_PUNCT_CHARS = frozenset("。！？；.!?;")
_TRAILING_WRAP_CHARS = " \t\r\n\"'”’）)】》]"


_DENSE_DISCUSSION_RE = re.compile(
    r"[？?]|对比|区别|差异|优缺点|还是|哪个|哪些|是否|有没有|发布|开源|标准|国标|版本|模型"
)
_ROLLING_TERM_STOPWORDS = frozenset({
    "一是", "二是", "三是", "四是", "就是", "不是", "还是", "也是", "都是", "只是",
    "这个", "那个", "这些", "那些", "这里", "那里", "这样", "那样", "这么", "那么",
    "问题", "验证", "确认", "情况", "事情", "东西", "方面", "部分", "内容", "结果",
    "我们", "咱们", "他们", "她们", "大家", "自己", "别人", "其实", "然后", "所以",
    "因为", "但是", "不过", "如果", "比如", "现在", "目前", "今天", "刚才", "后面",
    "前面", "时候", "地方", "意思", "做法", "方式", "步骤", "状态", "条件", "前提",
})
_ROLLING_CJK_STOP_PREFIXES = tuple("这那一二三四第就也还都只把被给对跟在从向用要能会可不没说看做让想块")
_ROLLING_COLLOQUIAL_SUBSTRINGS = (
    "怎么", "不可能", "这个", "那个", "不是", "就是", "我的", "你的", "他的",
    "什么", "为啥", "啥", "吗", "呢", "吧", "啊", "呀", "嘛", "了",
    "其实", "然后", "所以", "如果", "因为", "但是", "不过", "你说的", "我说的",
)


def _is_valid_rolling_term(term, marker="", definition=""):
    if not term or term.lower() in _ROLLING_TERM_STOPWORDS:
        return False
    if any(sub in term for sub in _ROLLING_COLLOQUIAL_SUBSTRINGS):
        return False
    if re.search(r"(.)\1{2,}", term) or re.search(r"([\u4e00-\u9fff]{2})\1", term):
        return False
    has_ascii = any("a" <= c.lower() <= "z" for c in term)
    if not has_ascii:
        if len(term) > 8 or term.startswith(_ROLLING_CJK_STOP_PREFIXES):
            return False
        if marker == "意思是" and (len(term) > 6 or "的" in term):
            return False
    if definition:
        norm_term = term.strip().lower()
        norm_def = definition.strip().lower()
        if norm_def == norm_term:
            return False
        if not has_ascii and norm_term in norm_def:
            residual = re.sub(r"^(?:咱们|我们|这个|那个|所谓)", "", norm_def.replace(norm_term, ""))
            residual = residual.replace("的", "").strip()
            if len(residual) <= 3:
                return False
    return True


def coordinator_lane(meeting):
    return "realtime" if meeting.get("input_kind", "live") != "audio_file" and meeting["state"] == "active" else "background"


def research_priority(question):
    if question.get("manual_requested") or question.get("priority", 0):
        return 0
    return 1 if question.get("request_kind") == "explicit" and not question.get('defer_research') else 2


def wait_for_public_query(meeting, question):
    """Do not queue an external lookup without a permissible search term."""
    if (meeting.get('mode') != 'demo' and question['state'] in UNSTARTED
            and question.get('evidence_need') in {'public', 'mixed'}
            and not question.get('auto_query_pending')
            and (not question['public_query'] or (question.get('public_query_origin') == 'model'
                 and restrict_public_query(question['public_query'])))):
        question.update(state='needs_query', stage='请补充允许公开发送的检索词，再开始查证')


def transient_detection_failure(details):
    if not details or details.get("service") != "model":
        return False
    if details.get("code") == "http_error":
        return (details.get("http_status") in {408, 429, 500, 502, 503, 504}
                and details.get("provider_code") not in {"insufficient_quota", "insufficient_credits"})
    return details.get("code") in {"connect_timeout", "tls_handshake_timeout", "tls_handshake_interrupted", "read_timeout",
        "dns_error", "connection_refused", "network_unreachable", "connection_interrupted",
        "connection_error", "request_timeout"}


_ASR_ENTITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]*\d[A-Za-z0-9._-]*|[A-Za-z]{2,}(?:[-_.][A-Za-z0-9]+)*")
_VERSION_ENTITY_RE = re.compile(r"([A-Za-z]{1,16})[\s\-_]*([0-9]+(?:\.[0-9]+)*)")
_DUP_STOPWORDS_RE = re.compile(
    r"(?:的|了|与|和|及|在|对|中|是否|有何|什么|如何|怎么|吗|呢|到底|以及|还是|及其)"
)


def _one_edit_away(left, right):
    """Return True when two ASCII tokens are identical or within Levenshtein distance 1."""
    if left == right:
        return True
    if abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) <= 1
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    i = j = diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] != longer[j]:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
        else:
            i += 1
            j += 1
    return True


def _version_entity_pairs(*texts):
    """Extract normalized (model_prefix, version_string) tuples from question and brief texts."""
    pairs = set()
    for text in texts:
        for prefix, ver in _VERSION_ENTITY_RE.findall(text or ""):
            pairs.add((prefix.lower(), ver))
    return pairs


def _scoped_title_entities(title_text, query_text):
    """Extract normalized ASCII and versioned model/product tokens for near-duplicate scope matching."""
    tokens = {t.lower().replace("-", "").replace("_", "") for t in _ASR_ENTITY_RE.findall(title_text or "")}
    tokens |= {
        t.lower().replace("-", "").replace("_", "")
        for t in _ASR_ENTITY_RE.findall(query_text or "")
        if any(c.isdigit() for c in t) or (t and t[0].isupper())
    }
    tokens |= {p + v for p, v in _version_entity_pairs(title_text, query_text)}
    return tokens


def _title_bigrams(title_text):
    """Build character bigrams after stripping grammatical Chinese stopwords for overlap scoring."""
    cleaned = _DUP_STOPWORDS_RE.sub("", title_text or "")
    chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", cleaned.lower())
    if len(chars) < 2:
        return set()
    return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}


def _asr_entity_changed(old_text, new_text, question):
    """Detect whether automatic ASR refinement altered key ASCII/version entities tied to an insufficient question."""
    old_ents = {m.lower() for m in _ASR_ENTITY_RE.findall(old_text or "")}
    new_ents = {m.lower() for m in _ASR_ENTITY_RE.findall(new_text or "")}
    if old_ents == new_ents:
        return False
    q_text = ((question.get("title") or "") + " " + (question.get("public_query") or "")).lower()
    added = new_ents - old_ents
    removed = old_ents - new_ents
    return any(ent in q_text for ent in removed) or any(ent not in q_text for ent in added)


class Workbench(DetectionRecovery, MeetingArchive, MeetingStorage, SpeechWorkbench):
    def __init__(self, store, root, capabilities=None):
        self.store = store
        self.local_materials = MeetingReferences(self)
        self.memory_preferences = MemoryPreferences(store)
        self.business_memory = BusinessMemory(self)
        self._init_storage(root)
        self.boot_id = secrets.token_hex(16)
        self.capabilities = capabilities or {}
        self.capabilities.setdefault("topics_enabled", False)
        self.capabilities.setdefault("topic_ask_enabled", False)
        self.on_work_available = None
        # Embedded callers without a running publisher still need inline files.
        self.background_archives = False
        self._reading_after = (0, "")
        self._pause_offset = 0
        self._ephemeral_lock = threading.Lock()
        self._ephemeral_seq = {}
        self._ephemeral_levels = {}
        self._level_order = count(1)
        self._published_level_order = {}
        self._ephemeral_interims = {}
        self._interim_seq = {}
        self._ended_interim_tails = {}
        self._ephemeral_q_seq = {}
        self._ephemeral_model_deltas = {}
        self._etag_cache_version = -1
        self._etag_meetings = {}
        self._legacy_failure_cache = {}
        self._retrans_token_cache = {}
        self._home_version = store.write_version
        self._home_page_version = store.write_version
        self._q_version = store.write_version
        self._d_version = store.write_version
        self._m_version = store.write_version
        self._seg_reset_version = store.write_version
        self._home_cache_lock = threading.Lock()
        self._home_cache = OrderedDict()
        self._home_cache_version = (-1, -1)
        self._interim_write_local = threading.local()
        self._question_seg_index_lock = threading.Lock()
        self._question_seg_index = OrderedDict()
        self._question_seg_version = 0
        self._question_seg_unchanged_local = threading.local()
        self._tx_delta_local = threading.local()

        def _on_store_invalidate(external=False):
            tx_scope = None if external else getattr(self._tx_delta_local, "scope", None)
            interim_only = (not external) and bool(getattr(self._interim_write_local, "active", False))
            home_unchanged = (not external) and bool(getattr(self._interim_write_local, "home_unchanged", False))
            bump_home_page = external or not (interim_only or home_unchanged)
            with self._ephemeral_lock:
                if external or not interim_only:
                    self._home_version += 1
                if bump_home_page:
                    self._home_page_version += 1
                if tx_scope == "transcript_final_only":
                    self._m_version += 1
                else:
                    self._q_version += 1
                    self._d_version += 1
                    self._m_version += 1
                    self._seg_reset_version += 1
                if external:
                    self._etag_cache_version = -1
                    self._etag_meetings.clear()
            if bump_home_page:
                with self._home_cache_lock:
                    self._home_cache.clear()
                    self._home_cache_version = (-1, -1)
            if external or not (
                getattr(self._interim_write_local, "active", False)
                or getattr(self._question_seg_unchanged_local, "active", False)
            ):
                with self._question_seg_index_lock:
                    self._question_seg_version += 1
                    self._question_seg_index.clear()

        store.add_invalidation_listener(_on_store_invalidate)
        configured_root = str(Path(root).expanduser().resolve())
        with store.transaction() as db:
            row = db.execute("SELECT data FROM records WHERE kind='wb_schema' AND id='version'").fetchone()
            prev_ver = json.loads(row[0]).get("version", 0) if row else 0
            if prev_ver < 2:
                self._migrate_workbench_v2(db, configured_root)
                store._put(db, "wb_schema", "version", {"version": 2})

    @staticmethod
    def _fetch_meetings_by_ids(db, mids):
        meetings = {}
        mid_list = list(dict.fromkeys(mids))
        for offset in range(0, len(mid_list), 200):
            chunk = mid_list[offset:offset + 200]
            placeholders = ",".join("?" for _ in chunk)
            for mid, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_meeting' AND id IN ({placeholders})",
                chunk,
            ):
                meetings[mid] = json.loads(raw)
        return meetings

    @staticmethod
    def _cleanup_empty_legacy_temp_registry(root_dir):
        legacy_db = Path(root_dir) / ".zsjh-temporary.sqlite3"
        if not legacy_db.is_file() or legacy_db.is_symlink():
            return False
        try:
            conn = sqlite3.connect(legacy_db, timeout=0.5)
            try:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='temporary_files'"
                ).fetchone()
                count = conn.execute("SELECT COUNT(*) FROM temporary_files").fetchone()[0] if has_tbl else 0
            finally:
                conn.close()
            if count != 0:
                return False
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(legacy_db) + suffix)
                if p.is_file() and not p.is_symlink():
                    p.unlink(missing_ok=True)
            return True
        except (sqlite3.Error, OSError):
            return False

    def _prune_meeting_index_snapshots(self, m, *, keep):
        directory = m.get("directory")
        latest = m.get("index_path")
        if not directory or not latest or keep < 1:
            return False
        try:
            writer = self.writer_for(m)
            latest_abs = writer.path(latest)
            if not latest_abs.is_file() or latest_abs.is_symlink():
                return False
        except (OSError, LiveError):
            return False
        prior = [p for p in dict.fromkeys(m.get("index_paths") or ()) if p != latest]
        ordered = [*prior, latest]
        retained = ordered[-keep:]
        retained_names = {Path(p).name for p in retained}
        for old_rel in ordered[:-keep]:
            try:
                old_abs = writer.path(old_rel)
                if (_INDEX_SNAPSHOT_NAME_RE.fullmatch(old_abs.name)
                        and old_abs.name not in retained_names
                        and old_abs.is_file() and not old_abs.is_symlink()):
                    old_abs.unlink(missing_ok=True)
            except (OSError, LiveError):
                pass
        if keep == 1:
            try:
                meeting_dir = writer.path(directory)
                if meeting_dir.is_dir() and not meeting_dir.is_symlink():
                    for entry in meeting_dir.iterdir():
                        if (_INDEX_SNAPSHOT_NAME_RE.fullmatch(entry.name)
                                and entry.name not in retained_names
                                and entry.is_file() and not entry.is_symlink()):
                            entry.unlink(missing_ok=True)
            except (OSError, LiveError):
                pass
        surviving = [
            p for p in retained[:-1]
            if self._safe_index_exists(writer, p)
        ] + [latest]
        if m.get("index_paths") != surviving:
            m["index_paths"] = surviving
            return True
        return False

    @staticmethod
    def _safe_index_exists(writer, rel_path):
        try:
            p = writer.path(rel_path)
            return p.is_file() and not p.is_symlink()
        except (OSError, LiveError):
            return False

    def _migrate_workbench_v2(self, db, configured_root):
        self.store.run_storage_migration_v2(db)
        meetings = self.store._all(db, "wb_meeting")
        for m in meetings:
            if m.get("output_root") != configured_root:
                continue
            keep = 1 if m.get("state") == "ended" else MAX_ACTIVE_INDEX_SNAPSHOTS
            if self._prune_meeting_index_snapshots(m, keep=keep):
                self._save(db, m)
        self._cleanup_empty_legacy_temp_registry(configured_root)

    def _notify_work(self, *scopes):
        callback = getattr(self, "on_work_available", None)
        if callable(callback):
            try:
                if scopes:
                    try:
                        callback(scopes=scopes)
                    except TypeError:
                        callback()
                else:
                    callback()
            except Exception:
                pass

    def _meeting(self, db, principal, mid, write=False):
        m = self.store._get(db, "wb_meeting", mid)
        self.store._acl(db, principal, m["project_id"], {"owner", "member", "agent"} if write else None)
        require(m["state"] not in DELETION_FENCED_STATES, "会议正在删除或删除未完成，请在会议列表重试删除",
                409, code="meeting_deletion_fenced", deletion_state=m["state"])
        return m

    def _meeting_for_deletion(self, db, principal, mid):
        meeting = self.store._get(db, "wb_meeting", mid)
        self.store._acl(db, principal, meeting["project_id"], {"owner"})
        return meeting

    @staticmethod
    def _deletion_status(meeting):
        return {"id": meeting["id"], "state": meeting["state"], "created_at": meeting["created_at"],
                "title": "会议删除未完成" if meeting["state"] == "delete_failed" else "会议正在删除"}

    def _bump_ephemeral(self, mid):
        self._ephemeral_seq[mid] = self._ephemeral_seq.get(mid, 0) + 1

    def _set_ephemeral_level(self, mid, updated_at, level, *, order=None, version=None, accepts=True):
        """Publish a validated sample (or clear) in request order, never callback order."""
        if order is None:
            order = next(self._level_order)
        for attempt in range(4):
            with self._ephemeral_lock:
                if version is None or version == self.store.write_version:
                    # A newer reader may still have seen the pre-commit running state.
                    if not accepts:
                        self._ephemeral_levels.pop(mid, None)
                        self._published_level_order.pop(mid, None)
                        return
                    if order <= self._published_level_order.get(mid, 0):
                        return
                    self._published_level_order[mid] = order
                    if level is None:
                        self._ephemeral_levels.pop(mid, None)
                    else:
                        self._ephemeral_levels[mid] = (updated_at, level)
                    return
            if attempt == 3:
                break
            # A commit intervened after validation. Recheck the capture outside the
            # lock, including when the batch itself persisted a new capture status.
            try:
                with self.store.read_transaction() as db:
                    version = self.store.write_version
                    row = db.execute(
                        "SELECT json_extract(data,'$.state','$.capture') "
                        "FROM records WHERE kind='wb_meeting' AND id=?", (mid,),
                    ).fetchone()
                state, capture = json.loads(row[0]) if row else (None, None)
                accepts = self._capture_accepts_level({"state": state, "capture": capture})
                if accepts and level is not None and updated_at < capture.get("updated_at", 0):
                    return
            except (sqlite3.Error, LiveError, ValueError, TypeError):
                # A transient meter update must never turn a committed event into a failed receipt.
                break
        # A committed clear may still evict an older sample. Never create a
        # meeting key or overwrite a newer publication without a valid snapshot.
        if level is None:
            with self._ephemeral_lock:
                if 0 < self._published_level_order.get(mid, 0) < order:
                    self._ephemeral_levels.pop(mid, None)
                    if accepts:
                        self._published_level_order[mid] = order
                    else:
                        self._published_level_order.pop(mid, None)

    def _retire_level_if_unchanged(self, mid, order):
        with self._ephemeral_lock:
            if self._published_level_order.get(mid) == order:
                self._ephemeral_levels.pop(mid, None)
                self._published_level_order.pop(mid, None)

    @contextmanager
    def _interim_aware_transaction(self):
        self._interim_write_local.active = False
        self._question_seg_unchanged_local.active = False
        self._interim_write_local.home_unchanged = False
        self._tx_delta_local.scope = None
        try:
            with self.store.transaction() as db:
                self._question_seg_unchanged_local.active = True
                yield db
        finally:
            self._interim_write_local.active = False
            self._question_seg_unchanged_local.active = False
            self._interim_write_local.home_unchanged = False
            self._tx_delta_local.scope = None

    def _clear_ephemeral_interim(self, mid, sid):
        with self._ephemeral_lock:
            removed = False
            live = self._ephemeral_interims.get(mid)
            if live and sid in live:
                live.pop(sid, None)
                if not live:
                    self._ephemeral_interims.pop(mid, None)
                removed = True
            tail = self._ended_interim_tails.get(mid)
            if tail and sid in tail[1]:
                tail[1].pop(sid, None)
                if not tail[1]:
                    self._ended_interim_tails.pop(mid, None)
            if removed:
                self._interim_seq[mid] = self._interim_seq.get(mid, 0) + 1
                self._bump_ephemeral(mid)

    def _retire_ephemeral_interims_on_end(self, mid, ended_at):
        with self._ephemeral_lock:
            self._ephemeral_levels.pop(mid, None)
            self._published_level_order.pop(mid, None)
            live = self._ephemeral_interims.pop(mid, None)
            if live:
                self._ended_interim_tails[mid] = (ended_at + LIVE_TRANSCRIPT_TAIL_SECONDS + 5.0, live)
                self._interim_seq[mid] = self._interim_seq.get(mid, 0) + 1
                self._bump_ephemeral(mid)
            for expired_mid in [k for k, v in self._ended_interim_tails.items() if v[0] < ended_at]:
                self._ended_interim_tails.pop(expired_mid, None)

    def _clear_ephemeral_question(self, qid, mid=None):
        with self._ephemeral_lock:
            removed = False
            for key in [k for k in self._ephemeral_model_deltas if k[0] == qid]:
                self._ephemeral_model_deltas.pop(key, None)
                removed = True
            if removed and mid is not None:
                self._ephemeral_q_seq[mid] = self._ephemeral_q_seq.get(mid, 0) + 1
                self._bump_ephemeral(mid)

    def _clear_ephemeral_meeting(self, mid, qids=()):
        qset = set(qids)
        with self._ephemeral_lock:
            self._ephemeral_levels.pop(mid, None)
            self._published_level_order.pop(mid, None)
            self._ephemeral_interims.pop(mid, None)
            self._interim_seq.pop(mid, None)
            self._ended_interim_tails.pop(mid, None)
            self._ephemeral_q_seq.pop(mid, None)
            self._ephemeral_seq.pop(mid, None)
            if qset:
                for key in [k for k in self._ephemeral_model_deltas if k[0] in qset]:
                    self._ephemeral_model_deltas.pop(key, None)

    @staticmethod
    def _capture_accepts_level(m):
        if m.get("state") != "active":
            return False
        cap = m.get("capture")
        if not isinstance(cap, dict):
            return False
        return cap.get("status") not in {"disconnected", "stopped", "completed", "failed", "cancelled", "interrupted"}

    def _apply_ephemeral_question(self, q, *, consume=False):
        key = (q["id"], q.get("version"), q.get("generation"), q.get("lease_id"))
        with self._ephemeral_lock:
            raw = self._ephemeral_model_deltas.get(key)
            delta = dict(raw) if raw else None
        if not delta:
            return
        p = q.setdefault("progress", {"events": [], "sources": []})
        if delta["updated_at"] >= p.get("updated_at", 0):
            p["updated_at"] = delta["updated_at"]
            model = p.setdefault("model", {})
            for name, val in delta.items():
                if name != "updated_at":
                    model[name] = val

    @staticmethod
    def _hydrate_meeting_summary(db, m):
        summary = m.get("summary")
        if not isinstance(summary, dict) or "result" in summary:
            return m
        if "has_result" not in summary:
            return m
        if summary.get("has_result"):
            row = db.execute(
                "SELECT data FROM records WHERE kind='wb_meeting_summary' AND id=?",
                (m["id"],),
            ).fetchone()
            if row and (result := json.loads(row[0]).get("result")):
                summary["result"] = result
            else:
                # Preserve the missing-record sentinel across unrelated saves.
                summary["incomplete"] = True
        else:
            summary["result"] = None
        return m

    def _save(self, db, m, *, flush_ephemeral_level=True):
        lvl = None
        if flush_ephemeral_level:
            mid = m["id"]
            with self._ephemeral_lock:
                if self._capture_accepts_level(m):
                    lvl = self._ephemeral_levels.get(mid)
                elif (order := self._published_level_order.get(mid)) is not None:
                    self.store.notify_after_commit(db, lambda: self._retire_level_if_unchanged(mid, order))
        if lvl and lvl[0] >= m["capture"].get("updated_at", 0):
            m["capture"].update(updated_at=lvl[0], level=lvl[1])
        m.pop("audio_archive_pending", None)
        to_store = m
        summary = m.get("summary")
        if isinstance(summary, dict):
            if "result" in summary:
                res = summary["result"]
                persisted_summary = {k: v for k, v in summary.items() if k != "result"}
                if res is not None:
                    res_hash = hashlib.sha256(encode(res).encode("utf-8")).hexdigest()
                    if summary.get("result_hash") != res_hash or summary.get("has_result") is not True:
                        self.store._put(db, "wb_meeting_summary", m["id"], {"meeting_id": m["id"], "result": res})
                    persisted_summary["has_result"] = True
                    persisted_summary["result_hash"] = res_hash
                    summary["has_result"] = True
                    summary["result_hash"] = res_hash
                else:
                    db.execute("DELETE FROM records WHERE kind='wb_meeting_summary' AND id=?", (m["id"],))
                    persisted_summary["has_result"] = False
                    persisted_summary.pop("result_hash", None)
                    summary["has_result"] = False
                    summary.pop("result_hash", None)
                to_store = {**m, "summary": persisted_summary}
            elif not summary.get("has_result"):
                db.execute("DELETE FROM records WHERE kind='wb_meeting_summary' AND id=?", (m["id"],))
                if "result_hash" in summary:
                    summary.pop("result_hash", None)
                    to_store = {**m, "summary": {k: v for k, v in summary.items() if k != "result_hash"}}
        else:
            db.execute("DELETE FROM records WHERE kind='wb_meeting_summary' AND id=?", (m["id"],))
        self.store._put(db, "wb_meeting", m["id"], to_store)

    def _event(self, db, m, kind, payload):
        self.store._append(db, m, uid("wb-event"), kind, "workbench", payload)

    @staticmethod
    def _redact_meeting_for_role(meeting, role):
        row = dict(meeting)
        # A scoped run and its recipient are only displayed by the owner's
        # local minutes endpoint. The general meeting feed is also shared.
        row.pop("private_draft", None)
        post = row.pop("post_minutes", None)
        row.pop("post_minutes_wait", None)
        row.pop("started_without_live_text", None)
        if post and role == "owner":
            row["post_minutes_enabled"] = bool(post.get("enabled"))
        row.pop("private_suggestion", None)
        if isinstance(row.get("summary"), dict):
            summary = dict(row["summary"])
            summary.pop("draft_grant", None)
            summary.pop("draft_delivery", None)
            if isinstance(summary.get("attempt"), dict) and "draft_recipient" in summary["attempt"]:
                summary["attempt"] = dict(summary["attempt"])
                summary["attempt"].pop("draft_recipient")
            row["summary"] = summary
        row.pop("transcript_reading", None)
        row.pop("audio_archive_pending", None)
        row.pop("transcript_archive_reading_refresh", None)
        row.pop("end_grant", None)
        if any("verified_track_archive" in track or "legacy_verified_identity" in track for track in row.get("recordings", ())):
            row["recordings"] = [{k: v for k, v in track.items()
                                  if k not in {"verified_track_archive", "legacy_verified_identity"}}
                                 for track in row["recordings"]]
        if role == "owner" and (reading := public_reading(meeting)):
            row["transcript_reading"] = reading
        if role != "owner":
            if isinstance(row.get("permissions"), dict):
                row["permissions"] = {k: v for k, v in row["permissions"].items()
                                      if k not in {"search_recipient", "search_grant_id"}}
            if isinstance(row.get("summary"), dict):
                row["summary"] = {k: v for k, v in row["summary"].items()
                                  if k not in {"term_corrections", "document_revision", "document_epoch"}}
            if "minutes_document" in (row.get("base_files") or {}):
                row["base_files"] = {k: v for k, v in row["base_files"].items() if k != "minutes_document"}
            row.pop("claim_audit", None)
            if isinstance(row.get("scene_gate"), dict):
                row["scene_gate"] = {"mode": row["scene_gate"].get("mode", "work")}
        return row

    @staticmethod
    def _redact_question_for_role(question, role):
        if role == "owner" or not isinstance(question, dict) or "summary_term_correction" not in question:
            return question
        copy = dict(question)
        copy.pop("summary_term_correction", None)
        return copy

    def _items(self, db, kind, mid):
        return self.store._all_by_meeting(db, kind, mid)

    @staticmethod
    def _question_summaries(db, meeting_ids, *, readiness_only=False):
        # Avoid reading full question results for the home page and the updater.
        placeholders = ",".join("?" for _ in meeting_ids)
        state_filter = ("AND qm.state IN ('running','queued','backlog','waiting_dependency','candidate')"
                        if readiness_only else "")
        rows = db.execute(
            f"""SELECT qm.id, qm.meeting_id, qm.title, qm.state, qm.created_at, qm.updated_at,
                       qm.origin, qm.manual_requested, json_extract(r.data, '$.priority'),
                       json_extract(r.data, '$.basis_stale'), json_extract(r.data, '$.evidence_need'),
                       json_extract(r.data, '$.public_query'), json_extract(r.data, '$.public_query_origin'),
                       json_extract(r.data, '$.auto_query_pending')
                FROM wb_question_meta AS qm
                LEFT JOIN records AS r ON r.kind='wb_question'
                    AND r.id=CASE WHEN qm.state IN ('queued','backlog','candidate') THEN qm.id END
                WHERE qm.meeting_id IN ({placeholders}) {state_filter}""", meeting_ids)
        for (qid, mid, title, state, created, updated, origin, manual, priority, stale,
             need, query, query_origin, pending) in rows:
            q = dict(id=qid, meeting_id=mid, state=state, origin=origin, priority=int(priority or 0))
            if not readiness_only:
                q.update(title=title, created_at=created, updated_at=updated)
            if manual is not None:
                q["manual_requested"] = bool(manual)
            if state == "candidate":
                q.update(basis_stale=bool(stale), evidence_need=need, public_query=query,
                         public_query_origin=query_origin, auto_query_pending=bool(pending))
            yield q

    _HOME_CACHE_MAXSIZE = 32
    _HOME_INTERNAL_MEETING_KEYS = frozenset({
        "seq", "semantic_seq", "coordinator_cursor", "pending_since",
    })
    _HOME_IGNORED_SIG_KEYS = _HOME_INTERNAL_MEETING_KEYS | frozenset({
        "audio_archive_pending", "transcript_reading", "transcript_archive_reading_refresh", "end_grant",
    })

    @classmethod
    def _home_meeting_sig(cls, m):
        return encode({k: v for k, v in m.items() if k not in cls._HOME_IGNORED_SIG_KEYS})

    @staticmethod
    def _clone_json(val):
        t = type(val)
        if t is dict:
            return {k: Workbench._clone_json(v) for k, v in val.items()}
        if t is list:
            return [Workbench._clone_json(v) for v in val]
        return val

    def home(self, principal, *, copy=True):
        self.store.sync_external_version()
        ext_ver = self.store.external_version
        home_ver = self._home_page_version
        project_id = principal["project_id"]
        actor_id = principal["id"]
        role = principal.get("role")
        caps_sig = digest(encode(self._public_capabilities(principal)))[:16] if role is not None else None
        cache_key = (
            (ext_ver, home_ver, project_id, actor_id, role, caps_sig)
            if caps_sig is not None
            else None
        )
        if cache_key is not None:
            with self._home_cache_lock:
                cached_entry = self._home_cache.get(cache_key)
                if cached_entry is not None:
                    self._home_cache.move_to_end(cache_key)
            if cached_entry is not None:
                cached_payload, cached_encoded = cached_entry
                if not copy:
                    return {**cached_payload, "capabilities": dict(cached_payload["capabilities"])}
                if cached_encoded is None:
                    cached_encoded = encode(cached_payload)
                return json.loads(cached_encoded)
        with self.store.read_transaction() as db:
            member = self.store._acl(db, principal, project_id)
            all_meetings = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT data FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.project_id')=?",
                    (project_id,),
                )
            ]
            deletion_status = ([self._deletion_status(m) for m in all_meetings if m["state"] in DELETION_FENCED_STATES]
                               if member["role"] == "owner" else [])
            meetings = [m for m in all_meetings if m["state"] not in DELETION_FENCED_STATES]
            mid_list = [m["id"] for m in meetings]
            mid_set = set(mid_list)
            q_stats_by_mid = {}
            saved_docs_by_mid = {}
            has_unsaved_doc = False
            materials = []
            for offset in range(0, len(mid_list), 200):
                chunk = mid_list[offset:offset + 200]
                placeholders = ",".join("?" for _ in chunk)
                for mid, q_cnt, max_q_ts in db.execute(
                    f"""SELECT meeting_id, COUNT(*), MAX(COALESCE(updated_at, created_at))
                        FROM wb_question_meta
                        WHERE meeting_id IN ({placeholders})
                        GROUP BY meeting_id""",
                    chunk,
                ):
                    q_stats_by_mid[mid] = (int(q_cnt or 0), max_q_ts)
                for mid, saved_cnt, unsaved_cnt in db.execute(
                    f"""SELECT meeting_id,
                               SUM(CASE WHEN state='saved' THEN 1 ELSE 0 END),
                               SUM(CASE WHEN state IN ('pending','save_failed') THEN 1 ELSE 0 END)
                        FROM wb_document_meta
                        WHERE meeting_id IN ({placeholders})
                        GROUP BY meeting_id""",
                    chunk,
                ):
                    saved_docs_by_mid[mid] = int(saved_cnt or 0)
                    if unsaved_cnt:
                        has_unsaved_doc = True
                for did, d_mid, qid, title, qver, d_state, basis_stale, d_created_at, q_mid in db.execute(
                    f"""SELECT dm.id, dm.meeting_id, qm.id, qm.title, dm.question_version,
                               dm.state, dm.basis_stale, dm.created_at, qm.meeting_id
                        FROM wb_document_meta AS dm
                        JOIN wb_question_meta AS qm ON qm.id = dm.question_id
                        WHERE dm.meeting_id IN ({placeholders})
                          AND COALESCE(dm.state, '') != 'superseded'""",
                    chunk,
                ):
                    if q_mid in mid_set:
                        materials.append({
                            "id": did, "meeting_id": d_mid, "question_id": qid,
                            "title": title, "version": qver, "state": d_state,
                            "basis_stale": bool(basis_stale), "created_at": d_created_at,
                        })
            rows = []
            for m in meetings:
                q_count, max_q_ts = q_stats_by_mid.get(m["id"], (0, None))
                base_count = sum(f["state"] == "saved" for f in m.get("base_files", {}).values())
                audio_count = sum(r["state"] in {"saved", "partial"} for r in m.get("recordings", []))
                row = self._redact_meeting_for_role(m, member["role"])
                for internal_key in self._HOME_INTERNAL_MEETING_KEYS:
                    row.pop(internal_key, None)
                if isinstance(row.get("summary"), dict) and ("result" in row["summary"] or "result_hash" in row["summary"]):
                    row["summary"] = {k: v for k, v in row["summary"].items() if k not in {"result", "result_hash"}}
                row["question_count"] = q_count
                row["document_count"] = saved_docs_by_mid.get(m["id"], 0) + base_count + audio_count
                ts_candidates = [
                    m["created_at"], m.get("renamed_at", 0), m.get("ended_at", 0),
                    m.get("capture", {}).get("updated_at", 0),
                ]
                if max_q_ts is not None:
                    ts_candidates.append(max_q_ts)
                row["updated_at"] = max(ts_candidates)
                rows.append(row)
            meeting_readiness = self._update_readiness(all_meetings, (), ())
            if not meeting_readiness["can_install"]:
                readiness = meeting_readiness
            else:
                readiness_questions = []
                for offset in range(0, len(mid_list), 200):
                    chunk = mid_list[offset:offset + 200]
                    readiness_questions.extend(self._question_summaries(db, chunk, readiness_only=True))
                readiness = self._update_readiness(
                    all_meetings,
                    readiness_questions,
                    ({"state": "pending"},) if has_unsaved_doc else (),
                )
            payload = {"member": member, "project": self.store._get(db, "project", project_id),
                       "meetings": sorted(rows, key=lambda m: m["updated_at"], reverse=True),
                       "materials": sorted(materials, key=lambda d: d["created_at"], reverse=True),
                       "deletion_status": sorted(deletion_status, key=lambda m: m["created_at"], reverse=True),
                       "capabilities": self._public_capabilities(member),
                       "update_readiness": readiness}
            if member["role"] == "owner":
                payload["feishu_needs_confirmation"] = project_home_confirmation(db, member)
        if (cache_key is not None
                and member["role"] == role
                and self.store.sync_external_version() >= 0
                and self.store.external_version == ext_ver
                and self._home_page_version == home_ver
                and digest(encode(self._public_capabilities(principal)))[:16] == caps_sig):
            if copy:
                cached_encoded = encode(payload)
                cache_entry = (json.loads(cached_encoded), cached_encoded)
            else:
                cache_entry = (payload, None)
            with self._home_cache_lock:
                if self.store.external_version == ext_ver and self._home_page_version == home_ver:
                    if self._home_cache_version != (ext_ver, home_ver):
                        self._home_cache.clear()
                        self._home_cache_version = (ext_ver, home_ver)
                    self._home_cache[cache_key] = cache_entry
                    self._home_cache.move_to_end(cache_key)
                    while len(self._home_cache) > self._HOME_CACHE_MAXSIZE:
                        self._home_cache.popitem(last=False)
        if not copy:
            return {**payload, "capabilities": dict(payload["capabilities"])}
        return payload

    def update_readiness(self, principal):
        pid = principal["project_id"]
        if sl := getattr(self, "speaker_local", None):
            sl.sweep_stale_jobs_if_needed(pid)
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid)
            reason = ""
            if db.execute(
                """SELECT 1 FROM records INDEXED BY idx_wb_m_active_del
                   WHERE kind='wb_meeting'
                     AND json_extract(data,'$.state') IN ('active','deleting')
                     AND json_extract(data,'$.state')='active'
                     AND json_extract(data,'$.project_id')=? LIMIT 1""",
                (pid,),
            ).fetchone():
                reason = "请先结束进行中的会议或音频导入，再安装更新。"
            elif db.execute(
                """SELECT 1 FROM records INDEXED BY idx_wb_m_active_del
                   WHERE kind='wb_meeting'
                     AND json_extract(data,'$.state') IN ('active','deleting')
                     AND json_extract(data,'$.state')='deleting'
                     AND json_extract(data,'$.project_id')=? LIMIT 1""",
                (pid,),
            ).fetchone():
                reason = "正在清理会议，请等待删除完成后再安装更新。"
            elif bool((sl := getattr(self, "speaker_local", None)) and sl.has_pending_work(db, pid)):
                reason = "本机发言人分析或声纹样本清理尚未完成，请稍候再安装更新。"
            elif (
                db.execute(
                    f"""SELECT 1 FROM records INDEXED BY idx_wb_m_coord_state_v2
                        WHERE {WB_MEETING_COORD_ACTIVE_WHERE}
                          AND json_extract(data,'$.project_id')=?
                          AND (json_extract(data,'$.coordinator_state')='running'
                               OR COALESCE(json_extract(data,'$.research_paused'),0)=0)
                        LIMIT 1""",
                    (pid,),
                ).fetchone()
                or db.execute(
                    f"""SELECT 1 FROM records INDEXED BY idx_wb_m_summary_state_v2
                        WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE}
                          AND json_extract(data,'$.project_id')=?
                        LIMIT 1""",
                    (pid,),
                ).fetchone()
                or db.execute(
                    f"""SELECT 1 FROM records INDEXED BY idx_wb_m_audit_state_v2
                        WHERE {WB_MEETING_AUDIT_ACTIVE_WHERE}
                          AND json_extract(data,'$.project_id')=?
                        LIMIT 1""",
                    (pid,),
                ).fetchone()
            ):
                reason = "问题识别、会议总结或风险审校尚未完成，请完成后再安装更新。"
            else:
                meeting_cache = {}
                for raw_q, mid, raw_m in db.execute(
                    """SELECT q.data, m.id, m.data
                       FROM records AS q
                       JOIN records AS m ON m.kind='wb_meeting' AND m.id=json_extract(q.data,'$.meeting_id')
                       WHERE q.kind='wb_question'
                         AND json_extract(q.data,'$.state') IN ('running','queued','backlog','waiting_dependency','candidate')
                         AND json_extract(m.data,'$.project_id')=?
                         AND json_extract(m.data,'$.state') NOT IN ('deleting','delete_failed')""",
                    (pid,),
                ):
                    q = json.loads(raw_q)
                    q.setdefault("basis_stale", False)
                    m = meeting_cache.get(mid)
                    if m is None:
                        m = json.loads(raw_m)
                        meeting_cache[mid] = m
                    if (q["state"] == "running"
                            or self._candidate_ready(m, q)
                            or (q["state"] in {"queued", "backlog", "waiting_dependency"}
                                and not self._automation_held(m, q))):
                        reason = "查证任务尚未完成，请完成或暂停后再安装更新。"
                        break
                if not reason and db.execute(
                    """SELECT 1 FROM wb_document_meta AS dm
                       JOIN records AS m ON m.kind='wb_meeting' AND m.id=dm.meeting_id
                       WHERE dm.state IN ('pending','save_failed')
                         AND json_extract(m.data,'$.project_id')=?
                         AND json_extract(m.data,'$.state') NOT IN ('deleting','delete_failed')
                       LIMIT 1""",
                    (pid,),
                ).fetchone():
                    reason = "还有文档未保存，请保存后再安装更新。"
            return {'can_install': not reason, 'reason': reason}

    def state_etag(self, principal, scope, mid=None):
        store_ver = self.store.sync_external_version()
        home_ver = self._home_page_version
        if mid is not None:
            cached_proj = None
            with self._ephemeral_lock:
                if self._etag_cache_version == home_ver:
                    cached_proj = self._etag_meetings.get(mid)
            cached_member = self.store.cached_member(principal["id"])
            if cached_proj is not None and cached_member is not None:
                require(cached_member["enabled"] and cached_member["project_id"] == cached_proj)
            else:
                with self.store.read_transaction() as db:
                    m = self._meeting(db, principal, mid)
                    if (store_ver == self.store.sync_external_version()
                            and home_ver == self._home_page_version):
                        with self._ephemeral_lock:
                            if self._etag_cache_version != home_ver:
                                self._etag_meetings.clear()
                                self._etag_cache_version = home_ver
                            self._etag_meetings[mid] = m["project_id"]
        ver = home_ver if scope == "home" else store_ver
        ephem = 0
        if mid is not None and scope == "snapshot":
            with self._ephemeral_lock:
                ephem = self._ephemeral_seq.get(mid, 0)
        caps = self.capabilities
        public_caps = self._public_capabilities(principal)
        caps_sig = digest(encode(public_caps))[:16]
        return (
            f'"{scope}:{mid or ""}:{self.boot_id}:{ver}:{ephem}:'
            f'{caps.get("settings_revision", 0)}:{int(bool(caps.get("model_enabled")))}:'
            f'{int(bool(caps.get("search_enabled")))}:{caps.get("speech_provider", "")}:'
            f'{caps.get("speech_file_provider", "")}:{caps_sig}:{principal["id"]}:{principal["role"]}"'
        )

    def _public_capabilities(self, principal):
        # Search target paths, approval tokens, and experimental topic flags are owner-only.
        if principal["role"] == "owner":
            topics_on = bool(self.capabilities.get("topics_enabled", False))
            topic_ask_on = bool(topics_on and self.capabilities.get("topic_ask_enabled", False))
            out = {**self.capabilities, "topics_enabled": topics_on, "topic_ask_enabled": topic_ask_on}
            if (ask := getattr(self, "meeting_ask", None)) is not None and principal.get("project_id"):
                out["meeting_defaults"] = ask.project_meeting_defaults(principal["project_id"], principal["id"])
            return out
        return {k: v for k, v in self.capabilities.items()
                if k not in {"search_consent", "search_destination", "topics_enabled", "topic_ask_enabled", "features",
                             "scene_gate_enabled", "claim_audit_enabled", "meeting_defaults"}}

    def _update_readiness(self, meetings, questions, documents, *, speaker_busy=False):
        reason = ""
        by_id = {m['id']: m for m in meetings}
        if any(m['state'] == 'active' for m in meetings):
            reason = "请先结束进行中的会议或音频导入，再安装更新。"
        elif any(m['state'] == 'deleting' for m in meetings):
            reason = "正在清理会议，请等待删除完成后再安装更新。"
        elif speaker_busy:
            reason = "本机发言人分析或声纹样本清理尚未完成，请稍候再安装更新。"
        elif any(m.get('coordinator_state') == 'running' or (
                not m.get('research_paused') and m.get('coordinator_state') in {'pending', 'retry_wait'})
                or m.get('summary', {}).get('state') in {'pending', 'running'}
                or m.get('claim_audit', {}).get('state') in {'pending', 'running'} for m in meetings):
            reason = "问题识别、会议总结或风险审校尚未完成，请完成后再安装更新。"
        elif any(q['state'] == 'running' or self._candidate_ready(by_id[q['meeting_id']], q)
                 or (q['state'] in {'queued', 'backlog', 'waiting_dependency'}
                     and not self._automation_held(by_id[q['meeting_id']], q)) for q in questions):
            reason = "查证任务尚未完成，请完成或暂停后再安装更新。"
        elif any(d['state'] in {'pending', 'save_failed'} for d in documents):
            reason = "还有文档未保存，请保存后再安装更新。"
        return {'can_install': not reason, 'reason': reason}

    def create(self, principal, value, *, require_recipient=False):
        ask = getattr(self, 'meeting_ask', None)
        with (ask.settings.lock if ask else nullcontext()), self.store.transaction() as db:
            self.store._acl(db, principal, principal["project_id"], {"owner", "member"})
            project = self.store._get(db, "project", principal["project_id"])
            require(value.data_scope != "synthetic" or project.get("data_scope") == "synthetic", "合成会议必须位于独立合成项目", 409)
            model_allowed = principal["role"] == "owner" and bool(self.capabilities.get("model_enabled"))
            search_allowed = model_allowed and bool(self.capabilities.get("search_enabled"))
            permissions = value.permissions if value.permissions is not None else MeetingPermissions(
                model=model_allowed, search=search_allowed, auto_search=search_allowed)
            if permissions.model or permissions.search or permissions.auto_search or permissions.auto_summary:
                self.store._acl(db, principal, project["id"], {"owner"})
            if value.save_as_default:
                require(value.data_scope == "real", "示例会议不保存为正式常用模式", 400)
                self.store._acl(db, principal, project["id"], {"owner"})
            self._validate_permissions(permissions)
            if value.audio_digest:
                require(value.input_kind == "audio_file", "仅导入音频时可指定录音标识", 400)
                self._check_audio_import(db, project["id"], value.audio_digest)
            perm_dump = permissions.model_dump()
            if perm_dump.get("auto_summary") is None:
                perm_dump["auto_summary"] = bool(permissions.model)
            now = time.time()
            time_fields = {"occurred_at", "time_source", "time_trusted", "time_precision"} & value.model_fields_set
            time_meta = resolve_meeting_time(
                occurred_at=value.occurred_at,
                time_source=value.time_source,
                time_trusted=value.time_trusted,
                time_precision=value.time_precision,
                input_kind=value.input_kind,
                default_live_iso=datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                explicit_fields=time_fields,
            )
            m = {"id": uid("wb"), "project_id": project["id"], "title": value.title.strip(),
                 "data_scope": value.data_scope, "mode": "live", "input_kind": value.input_kind,
                 "state": "active", "research_paused": False,
                 "created_at": now, **time_meta,
                 "seq": 0, "semantic_seq": 0, "coordinator_cursor": 0,
                 "coordinator_state": "idle", "capture": {"status": "disconnected"}, "generation": 1,
                 "permissions": {**perm_dump, "updated_at": now, "actor_id": principal["id"]}}
            self._bind_model(db, m, permissions, require_recipient)
            self._bind_search(db, m, permissions, require_recipient)
            if value.post_minutes is not None:
                from live import post_minutes
                require(value.data_scope == "real" and value.input_kind == "live" and ask is not None,
                        "会后纪要设置仅适用于新建的正式会议", 400)
                m["post_minutes"] = post_minutes.save(self, db, principal, value.post_minutes)
                m["started_without_live_text"] = not permissions.model
                m["permissions"]["auto_summary"] = False
            if value.save_as_default and ask is not None:
                ask.save_meeting_defaults_in(
                    db,
                    principal,
                    audio_source=value.audio_source,
                    permissions=permissions,
                )
            m["output_root"] = self.store._get(db, "wb_storage", "default")["output_root"]
            writer = self.writer_for(m)
            m["directory"] = writer.meeting_dir(m)
            writer.path(m["directory"]).mkdir(mode=0o700)
            from live.meeting_archive import runtime_identity
            created = {"data_scope": m["data_scope"]}
            if os.environ.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS") != "1":
                created["input_kind"] = m["input_kind"]
                created["runtime"] = runtime_identity(include_backend=True)
            self._event(db, m, "meeting.created", created)
            self._save(db, m)
            if (sl := getattr(self, "speaker_local", None)) and m.get("mode") != "demo":
                sl.init_new_meeting_in(db, m, principal["id"])
        self.publish_index(m["id"])
        return m

    def rename_meeting(self, principal, mid, title):
        title = title.strip()
        require(bool(title) and len(title) <= 120 and not any(ord(c) < 32 or ord(c) == 127 for c in title),
                "会议名称需为 1～120 个字符，不能包含换行或控制字符", 400)
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议内容已清理，仅可删除记录", 409)
            summary = m.get("summary", {})
            if summary.get("has_result") or summary.get("result"):
                summary.setdefault("visible_title", m["title"])
            if summary.get("state") in {"pending", "running"}:
                self._end_attempt(db, m, "failed", "context_changed")
            if m["title"] != title:
                invalidate_reading(m, source_changed=False)
                reading_invalidated = bool(m.get("transcript_reading"))
                if document := m.get("base_files", {}).get("minutes_document"):
                    # The title is part of the local Markdown. Renaming a
                    # meeting does not authorize a new file or a vault write.
                    document.update(state="outdated")
            else:
                reading_invalidated = False
            m.update(title=title, renamed_at=time.time())
            if summary.get("error") == "context_changed" and not (summary.get("has_result") or summary.get("result")):
                from live.meeting_archive import final_segments, render_summary
                self._archive_file(db, m, "summary", render_summary(m, final_segments(self, db, m), status="failed"),
                                   "03-会议纪要-状态")
            self._event(db, m, "meeting.renamed", {})
            self._save(db, m)
        # Keep the directory stable: recordings and in-flight tasks own its path.
        self.publish_index(mid)
        self._notify_work("reading") if reading_invalidated else self._notify_work()
        return self._redact_meeting_for_role(m, "owner")

    def update_meeting_time(self, principal, mid, value):
        """Revise optional original meeting time metadata without overwriting created_at (V3.1 §03.4)."""
        try:
            revision = value if isinstance(value, MeetingTimeUpdate) else MeetingTimeUpdate.model_validate(value)
        except (ValidationError, ValueError):
            raise LiveError("请填写有效的原始会议日期或时间，且未核实来源不可标记为可信", 400) from None
        effective_source = revision.time_source
        if effective_source is None and revision.occurred_at is not None and revision.time_trusted is not False:
            effective_source = "user_confirmed"
        try:
            time_meta = resolve_meeting_time(
                occurred_at=revision.occurred_at,
                time_source=effective_source,
                time_trusted=revision.time_trusted,
                time_precision=revision.time_precision,
                input_kind="audio_file",
                explicit_fields=revision.model_fields_set or {"occurred_at"},
            )
        except ValueError:
            raise LiveError("请填写有效的原始会议日期或时间，且未核实来源不可标记为可信", 400) from None
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(
                m["state"] not in DELETION_FENCED_STATES | {"expired"},
                "会议已不可用，无法修改原始会议日期",
                409,
            )
            created_at = m["created_at"]
            now = time.time()
            m.update(**time_meta, created_at=created_at, time_updated_at=now)
            self._event(db, m, "meeting.time_updated", dict(time_meta))
            self._save(db, m)
            if hasattr(self.business_memory, "on_meeting_time_updated"):
                self.business_memory.on_meeting_time_updated(db, m, updated_at=now)
        if ask := getattr(self, "meeting_ask", None):
            if hasattr(ask, "refresh_artifact_turns"):
                ask.refresh_artifact_turns(m["project_id"])
            else:
                ask.forget_meeting(mid)
        self.publish_index(mid)
        return self._redact_meeting_for_role(m, "owner")

    def _deletion_directory(self, db, meeting):
        relative = meeting.get("directory", "")
        if not relative:
            return None
        require(len(Path(relative).parts) == 1 and relative.endswith("-" + meeting["id"][-8:]),
                "会议文件夹归属无法确认，已停止删除", 409)
        writer = self.writer_for(meeting)
        directory = writer.path(relative)
        require(directory.parent == writer.root and not directory.is_symlink()
                and (not directory.exists() or directory.is_dir()), "会议文件夹位置异常，已停止删除", 409)
        dir_str = str(directory)
        dir_prefix = dir_str + os.sep
        dir_prefix_hi = dir_str + chr(ord(os.sep) + 1)
        overlapping = db.execute(
            f"""SELECT json_extract(data,'$.output_root'), json_extract(data,'$.directory')
                FROM records INDEXED BY idx_wb_m_dir
                WHERE kind='wb_meeting' AND json_extract(data,'$.directory')=? AND id!=?
                UNION ALL
                SELECT json_extract(data,'$.output_root'), json_extract(data,'$.directory')
                FROM records INDEXED BY idx_wb_m_out_root
                WHERE kind='wb_meeting' AND json_extract(data,'$.output_root')=? AND id!=?
                UNION ALL
                SELECT json_extract(data,'$.output_root'), json_extract(data,'$.directory')
                FROM records INDEXED BY idx_wb_m_out_root
                WHERE kind='wb_meeting'
                  AND json_extract(data,'$.output_root')>=? AND json_extract(data,'$.output_root')<?
                  AND id!=?
                UNION ALL
                SELECT json_extract(data,'$.output_root'), json_extract(data,'$.directory')
                FROM records INDEXED BY idx_wb_m_nested_path_v2
                WHERE {WB_MEETING_NESTED_PATH_WHERE} AND id!=?""",
            (relative, meeting["id"], dir_str, meeting["id"], dir_prefix, dir_prefix_hi, meeting["id"], meeting["id"]),
        ).fetchall()
        require(
            not any(
                (Path(other_root) / other_dir).is_relative_to(directory)
                for other_root, other_dir in overlapping
                if other_root and other_dir
            ),
            "会议文件夹被其他会议引用，已停止删除",
            409,
        )
        return directory

    def deletion_preview(self, principal, mid):
        with self.store.read_transaction() as db:
            m = self._meeting_for_deletion(db, principal, mid)
            if m["state"] in DELETION_FENCED_STATES:
                return self._deletion_status(m)
            directory = self._deletion_directory(db, m)
            files = sum(p.is_file() or p.is_symlink() for p in directory.rglob("*")) if directory and directory.exists() else 0
            q_count = db.execute("SELECT COUNT(*) FROM wb_question_meta WHERE meeting_id=?", (mid,)).fetchone()[0]
            s_count = db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?", (mid,)).fetchone()[0]
            return {"id": mid, "title": m["title"], "state": m["state"], "file_count": files,
                    "question_count": q_count,
                    "segment_count": s_count,
                    "directory": str(directory) if directory else "",
                    "audio_busy": m.get("audio_import", {}).get("state") == "processing"
                                  or any(r["state"] in {"recording", "copying"} for r in m.get("recordings", []))}

    @staticmethod
    def _delete_indexed_meeting_rows(db, kind, mid):
        if kind not in ('wb_segment', 'wb_question', 'wb_document'):
            raise ValueError("Unknown meeting projection")
        meta = kind + '_meta'
        # A projection can be missing or stale even when its row count is
        # correct. Keep the indexed lookup, but verify ownership in records.
        db.execute(
            f"DELETE FROM records WHERE kind='{kind}' "
            f"AND id IN (SELECT id FROM {meta} WHERE meeting_id=?) "
            "AND json_extract(data,'$.meeting_id')=?", (mid, mid),
        )
        # idx_records_meeting_id also covers legacy rows absent from the projection.
        if db.execute(
            f"SELECT 1 FROM records WHERE kind='{kind}' AND json_extract(data,'$.meeting_id')=? LIMIT 1",
            (mid,),
        ).fetchone():
            db.execute(
                f"DELETE FROM records WHERE kind='{kind}' AND json_extract(data,'$.meeting_id')=?", (mid,),
            )
        # Normal delete triggers have already removed the projections. Only
        # orphaned or misattributed entries can remain. Rebuild the latter
        # through the original triggers without changing the owner's content.
        if db.execute(f"SELECT 1 FROM {meta} WHERE meeting_id=? LIMIT 1", (mid,)).fetchone():
            db.execute(
                f"UPDATE records SET data=data WHERE kind='{kind}' "
                f"AND id IN (SELECT id FROM {meta} WHERE meeting_id=?)", (mid,),
            )
            db.execute(f"DELETE FROM {meta} WHERE meeting_id=?", (mid,))

    def delete_meeting(self, principal, mid, confirmation):
        require(confirmation == mid, "请确认要删除的会议后再操作", 400)
        with self.store.transaction() as db:
            m = self._meeting_for_deletion(db, principal, mid)
            require(m["state"] != "deleting", "会议正在删除，请稍后返回列表查看", 409,
                    code="meeting_deletion_fenced", deletion_state="deleting")
            # Before the first fence, validation failures leave an ordinary meeting alone.
            if m["state"] != "delete_failed":
                self._deletion_directory(db, m)
            require(m.get("audio_import", {}).get("state") != "processing"
                    and m.get("audio_retranscription", {}).get("state") != "processing"
                    and not any(r["state"] in {"recording", "copying"} for r in m.get("recordings", [])),
                    "请先停止本场收听或取消音频导入，等待音频保存完成后再删除", 409)
            # Commit the fence first. A crash or partial file failure must never
            # let recovery or a late model result recreate the meeting's files.
            m.update(state="deleting", research_paused=True, generation=m["generation"] + 1, coordinator_state="idle")
            db.execute("PRAGMA secure_delete=ON")
            self.store.ensure_deletion_indexes(db)
            fence_deleted_meeting(db, mid, m["project_id"])
            cleanup = getattr(self, "speaker_cleanup", None)
            speaker_owned = bool(cleanup and cleanup.fence_meeting_deletion(db, mid, m["project_id"], principal["id"]))
            if local_spk := getattr(self, "speaker_local", None):
                local_spk.delete_meeting(db, mid, m["project_id"])
            else:
                db.execute(
                    "DELETE FROM records WHERE kind IN ('wb_voice_local_meeting', 'wb_voice_local_undo') "
                    "AND id=? AND json_extract(data,'$.project_id')=?",
                    (mid, m["project_id"]),
                )
                db.execute(
                    "DELETE FROM records WHERE kind='wb_voice_local_live_seg' AND id>=? AND id<?",
                    (mid + ":", mid + ";"),
                )
            remove_materials(db, mid)
            self.memory_preferences.forget_meeting(db, mid, m["project_id"])
            self.business_memory.forget_meeting(db, mid, m["project_id"])
            from live.minutes_service import forget as forget_minutes
            forget_minutes(db, mid, m["project_id"])
            from live.obsidian_vault import VaultService
            VaultService.forget_meeting(db, mid, m["project_id"])
            if ask := getattr(self, "meeting_ask", None):
                ask.purge_meeting(db, mid, m["project_id"])
            db.execute("DELETE FROM records WHERE kind='wb_history_grant' AND json_extract(data,'$.meeting_id')=?", (mid,))
            deleted_qids = []
            for question in self._items(db, "wb_question", mid):
                deleted_qids.append(question["id"])
                if question["state"] in UNSTARTED | {"running", "waiting_dependency"}:
                    question.update(state="cancelled", stage="会议正在删除", generation=question["generation"] + 1)
                    self.store._put(db, "wb_question", question["id"], question)
            self.store.notify_after_commit(db, lambda qids=tuple(deleted_qids): self._clear_ephemeral_meeting(mid, qids))
            if m.get("summary", {}).get("state") in {"pending", "running"}:
                m["summary"]["state"] = "cancelled"
            if m.get("claim_audit", {}).get("state") in {"pending", "running"}:
                m["claim_audit"]["state"] = "cancelled"
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid))
            self._save(db, m)
        speaker_detail = {}
        if speaker_owned:
            cleanup_status = cleanup.after_meeting_deletion(mid, m["project_id"])
            if cleanup_status["state"] == "cleanup_pending":
                speaker_detail = {"speaker_cleanup_pending": True,
                                  "named_reading_cleanup_pending": bool(cleanup_status.get("pending_readings")
                                                                        or cleanup_status.get("reason"))}
        # Ask holds its in-memory lock before opening Store transactions. Invalidate
        # only after the fence commits, including when filesystem cleanup fails.
        if ask is not None:
            ask.forget_meeting(mid)
        error = None
        with self.store.read_transaction() as db:
            m = self._meeting_for_deletion(db, principal, mid)
            try:
                directory = self._deletion_directory(db, m)
            except (OSError, LiveError) as exc:
                directory = None
                error = ("没有权限清理会议文件夹，请检查文件夹权限后重试删除。" if isinstance(exc, PermissionError)
                         else str(exc) if isinstance(exc, LiveError) else "会议文件夹未能完全清理，请检查磁盘或文件占用后重试删除。")
        if error is None:
            try:
                if m.get("directory"):
                    self.writer_for(m).clean_temporaries(m["directory"])
                if directory and directory.exists():
                    shutil.rmtree(directory)
            except (OSError, LiveError) as exc:
                error = ("没有权限清理会议文件夹，请检查文件夹权限后重试删除。" if isinstance(exc, PermissionError)
                         else str(exc) if isinstance(exc, LiveError) else "会议文件夹未能完全清理，请检查磁盘或文件占用后重试删除。")
        with self.store.transaction() as db:
            db.execute("PRAGMA secure_delete=ON")
            m = self._meeting_for_deletion(db, principal, mid)
            if error is not None:
                m.update(state="delete_failed", deletion_error=error)
                self._save(db, m)
            else:
                # A concurrent writer may have changed the indexes during file
                # cleanup. Validate and repair in the purge transaction itself.
                self.store.ensure_deletion_indexes(db, mid)
                # Legacy rows may have only the key prefix. An explicit
                # owner in the source record takes precedence over that prefix.
                for kind in ("wb_segment", "wb_retranscript", SUMMARY_REVISION_RECORD):
                    db.execute(
                        "DELETE FROM records WHERE kind=? AND id>=? AND id<? "
                        "AND coalesce(json_extract(data,'$.meeting_id'), ?) = ?",
                        (kind, mid + ":", mid + ";", mid, mid),
                    )
                self._delete_indexed_meeting_rows(db, "wb_segment", mid)
                db.execute(
                    "DELETE FROM records WHERE kind='wb_retranscript' AND json_extract(data,'$.meeting_id')=?",
                    (mid,),
                )
                db.execute(
                    "DELETE FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?",
                    (SUMMARY_REVISION_RECORD, mid),
                )
                # Use the same owner-scoped fence for any late job, not a broad
                # cleanup by meeting id. This does not resurrect earlier receipts.
                fence_deleted_meeting(db, mid, m["project_id"])
                self._delete_indexed_meeting_rows(db, "wb_question", mid)
                self._delete_indexed_meeting_rows(db, "wb_document", mid)
                db.execute(
                    "DELETE FROM records WHERE kind='wb_question_source_text' AND json_extract(data,'$.meeting_id')=?",
                    (mid,),
                )
                db.execute(
                    "DELETE FROM records WHERE kind='wb_detection_task' AND json_extract(data,'$.meeting_id')=?",
                    (mid,),
                )
                db.execute(
                    "DELETE FROM records WHERE kind='wb_detection_action' AND json_extract(data,'$.meeting_id')=?",
                    (mid,),
                )
                self.store.optimize_segment_fts(db, incremental=True)
                db.execute("DELETE FROM events WHERE meeting=?", (mid,))
                db.execute("DELETE FROM records WHERE kind IN ('wb_meeting', 'wb_meeting_summary', 'wb_summary_revision_export') AND id=?", (mid,))
                self._drop_retrans_token_cache(mid)
            self.store.notify_after_commit(db, lambda qids=tuple(deleted_qids): self._clear_ephemeral_meeting(mid, qids))
        require(error is None,
                (error or "") + " 部分文件可能已清理；会议内容已停止访问，剩余文件可重试清理。",
                409, code="meeting_deletion_fenced", deletion_state="delete_failed", **speaker_detail)
        return {"deleted": True, "id": mid, **speaker_detail}

    def earlier_segments(self, principal, mid, before, after=0):
        require(isinstance(after, int) and not isinstance(after, bool) and 0 <= after < before,
                '发言分页位置无效', 400)
        limit = TRANSCRIPT_GAP_BACKFILL_LIMIT if after > 0 else TRANSCRIPT_PAGE_SIZE
        with self.store.read_transaction() as db:
            m = self._meeting(db, principal, mid)
            if after > 0:
                rows = db.execute("""SELECT s.data FROM wb_segment_meta AS sm
                    JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                    WHERE sm.meeting_id=? AND sm.type='transcript.final' AND sm.event_seq>? AND sm.event_seq<?
                    ORDER BY sm.event_seq DESC, sm.id DESC LIMIT ?""",
                    (mid, after, before, limit + 1)).fetchall()
            else:
                rows = db.execute("""SELECT s.data FROM wb_segment_meta AS sm
                    JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                    WHERE sm.meeting_id=? AND sm.type='transcript.final' AND sm.event_seq<?
                    ORDER BY sm.event_seq DESC, sm.id DESC LIMIT ?""",
                    (mid, before, limit + 1)).fetchall()
            page = [self._public_utterance(json.loads(row[0])) for row in reversed(rows[:limit])]
            more = len(rows) > limit
            return {'segments': page, 'has_more': more, 'next_before': page[0]['event_seq'] if more else None,
                    'revision_epoch': m.get('transcript_revision_epoch', 0)}

    @staticmethod
    def _search_fts_query(query):
        """Return a guaranteed-superset FTS5 MATCH query for literal substring prefiltering, or ''."""
        if unicodedata.normalize("NFKC", query) != query:
            return ""
        norm = query.casefold()
        terms = []
        for run in _FTS_CJK_RUN_RE.findall(norm):
            for i in range(len(run) - 1):
                terms.append(f'"{run[i:i + 2]}"')
        for m in _FTS_ASCII_WORD_RE.finditer(norm):
            if m.start() > 0:
                tok = m.group(0)
                at_end = m.end() == len(norm)
                # NFKC of the full text may compose the last query letter
                # with a following mark (e.g. cafe + combining acute).
                # Only require the stable prefix. instr() verifies the literal.
                if at_end and tok[-1].isalpha():
                    tok = tok[:-1]
                if tok:
                    terms.append(f'"{tok}"*' if at_end else f'"{tok}"')
        unique = list(dict.fromkeys(terms))[:16]
        return " AND ".join(unique)

    def search_meeting(self, principal, mid, query, segment_offset=0, question_offset=0):
        query = query.strip()
        require(0 < len(query) <= 200, "请输入不超过 200 字的搜索词", 400)
        require(isinstance(segment_offset, int) and 0 <= segment_offset <= 100000, "发言搜索分页位置无效", 400)
        require(isinstance(question_offset, int) and 0 <= question_offset <= 100000, "问题搜索分页位置无效", 400)
        with self.store.read_transaction() as db:
            self._meeting(db, principal, mid)
            meeting_seg_count = db.execute(
                "SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?",
                (mid,),
            ).fetchone()[0]
            rows = None
            segment_total = 0
            if meeting_seg_count == 0:
                rows = []
                segment_total = 0
            else:
                fts_query = self._search_fts_query(query)
                use_fts = False
                global_df = 0
                dirty_for_mid = 0
                if fts_query and meeting_seg_count > 3000:
                    try:
                        global_df = db.execute(
                            "SELECT COUNT(*) FROM (SELECT 1 FROM wb_segment_fts WHERE wb_segment_fts.tokens MATCH ? LIMIT 251)",
                            (fts_query,),
                        ).fetchone()[0]
                    except sqlite3.OperationalError:
                        global_df = 251
                    if global_df <= 250:
                        has_any_dirty = db.execute("SELECT 1 FROM wb_segment_fts_state WHERE dirty=1 LIMIT 1").fetchone()
                        if not has_any_dirty:
                            use_fts = True
                        else:
                            dirty_for_mid = db.execute(
                                "SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1 AND id>=? AND id<?",
                                (mid + ":", mid + ";"),
                            ).fetchone()[0]
                            if dirty_for_mid <= 256:
                                use_fts = True
                if use_fts and global_df == 0 and dirty_for_mid == 0:
                    rows = []
                    segment_total = 0
                elif use_fts:
                    try:
                        if dirty_for_mid == 0:
                            fts_filter = """FROM wb_segment_fts
                                JOIN records AS s ON s.kind='wb_segment' AND s.id=wb_segment_fts.seg_key
                                WHERE wb_segment_fts.tokens MATCH ? AND wb_segment_fts.mid=?
                                  AND json_extract(s.data,'$.type')='transcript.final'
                                  AND instr(lower(json_extract(s.data,'$.text')),lower(?))>0"""
                            rows = db.execute(
                                "SELECT s.data " + fts_filter
                                + " ORDER BY json_extract(s.data,'$.event_seq') DESC LIMIT 21 OFFSET ?",
                                (fts_query, mid, query, segment_offset),
                            ).fetchall()
                            if len(rows) <= 20 and (rows or segment_offset == 0):
                                segment_total = segment_offset + len(rows)
                            else:
                                segment_total = db.execute(
                                    "SELECT COUNT(*) " + fts_filter,
                                    (fts_query, mid, query),
                                ).fetchone()[0]
                        else:
                            union_cte = """WITH matched AS (
                                SELECT s.data AS data, json_extract(s.data,'$.event_seq') AS ev_seq
                                FROM wb_segment_fts
                                JOIN records AS s ON s.kind='wb_segment' AND s.id=wb_segment_fts.seg_key
                                WHERE wb_segment_fts.tokens MATCH ? AND wb_segment_fts.mid=?
                                  AND wb_segment_fts.seg_key NOT IN (
                                      SELECT id FROM wb_segment_fts_state WHERE dirty=1 AND id>=? AND id<?
                                  )
                                  AND json_extract(s.data,'$.type')='transcript.final'
                                  AND instr(lower(json_extract(s.data,'$.text')),lower(?))>0
                                UNION ALL
                                SELECT s.data AS data, json_extract(s.data,'$.event_seq') AS ev_seq
                                FROM wb_segment_fts_state AS st
                                JOIN records AS s ON s.kind='wb_segment' AND s.id=st.id
                                WHERE st.dirty=1 AND st.id>=? AND st.id<?
                                  AND json_extract(s.data,'$.type')='transcript.final'
                                  AND instr(lower(json_extract(s.data,'$.text')),lower(?))>0
                            ) """
                            union_params = (fts_query, mid, mid + ":", mid + ";", query, mid + ":", mid + ";", query)
                            rows = db.execute(
                                union_cte + "SELECT data FROM matched ORDER BY ev_seq DESC LIMIT 21 OFFSET ?",
                                (*union_params, segment_offset),
                            ).fetchall()
                            if len(rows) <= 20 and (rows or segment_offset == 0):
                                segment_total = segment_offset + len(rows)
                            else:
                                segment_total = db.execute(
                                    union_cte + "SELECT COUNT(*) FROM matched",
                                    union_params,
                                ).fetchone()[0]
                    except sqlite3.OperationalError:
                        rows = None
                if rows is None:
                    # Direct single-meeting PK range scan keeps literal punctuation/SQL wildcards
                    # exact, avoids cross-meeting FTS5 scans (mid UNINDEXED), and prefilters raw
                    # JSON bytes safely before JSON parsing when no JSON-escaped char is queried.
                    can_raw_prefilter = not any(c in '"\\/\b\f\n\r\t' or ord(c) < 32 for c in query)
                    if can_raw_prefilter:
                        has_ascii_alpha = any("A" <= c <= "Z" or "a" <= c <= "z" for c in query)
                        raw_match = (
                            "(instr(data, '\\u') > 0 OR instr(lower(data), lower(?)) > 0)"
                            if has_ascii_alpha
                            else "(instr(data, '\\u') > 0 OR instr(data, ?) > 0)"
                        )
                        segment_filter = f"""FROM records WHERE kind='wb_segment'
                            AND id>=? AND id<?
                            AND {raw_match}
                            AND json_extract(data,'$.type')='transcript.final'
                            AND instr(lower(json_extract(data,'$.text')),lower(?))>0"""
                        seg_params = (mid + ':', mid + ';', query, query)
                    else:
                        segment_filter = """FROM records WHERE kind='wb_segment'
                            AND id>=? AND id<? AND json_extract(data,'$.type')='transcript.final'
                            AND instr(lower(json_extract(data,'$.text')),lower(?))>0"""
                        seg_params = (mid + ':', mid + ';', query)
                    rows = db.execute(
                        "SELECT data " + segment_filter
                        + " ORDER BY json_extract(data,'$.event_seq') DESC LIMIT 21 OFFSET ?",
                        (*seg_params, segment_offset),
                    ).fetchall()
                    if len(rows) <= 20 and (rows or segment_offset == 0):
                        segment_total = segment_offset + len(rows)
                    else:
                        segment_total = db.execute("SELECT COUNT(*) " + segment_filter, seg_params).fetchone()[0]
            segments = [self._public_utterance(json.loads(row[0])) for row in rows[:20]]
            question_meta_filter = """FROM wb_question_meta AS qm
                WHERE qm.meeting_id=? AND qm.state!='superseded'
                AND instr(lower(qm.title),lower(?))>0"""
            questions = db.execute(
                """SELECT qm.id, qm.title, qm.state, json_extract(q.data,'$.version')
                   FROM wb_question_meta AS qm
                   LEFT JOIN records AS q ON q.kind='wb_question' AND q.id=qm.id
                   WHERE qm.meeting_id=? AND qm.state!='superseded'
                   AND instr(lower(qm.title),lower(?))>0
                   ORDER BY qm.created_at DESC LIMIT 21 OFFSET ?""",
                (mid, query, question_offset),
            ).fetchall()
            question_total = db.execute("SELECT COUNT(*) " + question_meta_filter,
                                        (mid, query)).fetchone()[0]
            return {"segments": [{key: segment.get(key) for key in
                        ("segment_id", "revision", "event_seq", "text", "source", "occurred_at", "received_at",
                         "audio_start_ms", "transcript_disputed")}
                        for segment in segments],
                    "questions": [{"id": row[0], "title": row[1], "state": row[2], "version": row[3]}
                        for row in questions[:20]],
                    "more_segments": segment_offset + len(rows) > 20 and segment_offset + 20 < segment_total,
                    "more_questions": question_offset + len(questions) > 20 and question_offset + 20 < question_total,
                    "segment_total": segment_total, "question_total": question_total,
                    "segment_offset": segment_offset, "question_offset": question_offset}

    def _live_ephemeral_interims_in(self, db, mid, meeting_state):
        if meeting_state != "active":
            return [], 0
        with self._ephemeral_lock:
            raw_interims = [dict(seg) for seg in (self._ephemeral_interims.get(mid) or {}).values()]
        if not raw_interims:
            return [], 0
        ephem_keys = [mid + ":" + s["id"] for s in raw_interims]
        placeholders = ",".join("?" for _ in ephem_keys)
        db_existing = {
            r[0]: r[1]
            for r in db.execute(
                f"SELECT id, type FROM wb_segment_meta WHERE id IN ({placeholders})",
                ephem_keys,
            )
        }
        live_interims = []
        ephem_new_count = 0
        for eseg in raw_interims:
            ekey = mid + ":" + eseg["id"]
            db_type = db_existing.get(ekey)
            if db_type is not None and db_type != "transcript.interim":
                continue
            live_interims.append(eseg)
            if db_type is None:
                ephem_new_count += 1
        live_interims.sort(key=lambda s: (s["event_seq"], mid + ":" + s["id"]))
        return live_interims, ephem_new_count

    def _build_delta_cursor(self, mid, m, actor, *, max_durable_seq, db_visible_count, retracted_count,
                            max_event_seq=None, extra_caps_sig="", db=None, bm_config=None, display_shared=False):
        caps_sig = digest(encode(self._public_capabilities(actor)))[:16]
        bm_suffix = ""
        if (
            db is not None
            and actor["role"] == "owner"
            and self.business_memory.should_attach_snapshot_continuity(db, m["project_id"], config=bm_config)
        ):
            bm_ep = self.business_memory._hotwords_epoch(db) or ""
            if bm_ep:
                bm_suffix = f".{bm_ep[:12]}"
        ds_suffix = ".ds1" if (display_shared or m.get("display_shared")) else ""
        with self._ephemeral_lock:
            q_ver = f"{self._q_version}:{self._ephemeral_q_seq.get(mid, 0)}"
            d_ver = str(self._d_version)
            m_ver = f"{self._m_version}{bm_suffix}{ds_suffix}:{caps_sig}:{extra_caps_sig}"
            interim_seq = self._interim_seq.get(mid, 0)
            seg_reset_ver = self._seg_reset_version
        ev_seq = int(m.get("seq", 0)) if max_event_seq is None else max(int(m.get("seq", 0)), int(max_event_seq))
        return {
            "boot": self.boot_id,
            "ext": self.store.external_version,
            "since_seq": int(max_durable_seq),
            "since_ev_seq": ev_seq,
            "db_seg_count": int(db_visible_count),
            "q_ver": q_ver,
            "d_ver": d_ver,
            "m_ver": m_ver,
            "interim_seq": int(interim_seq),
            "rev_epoch": int(m.get("transcript_revision_epoch", 0)),
            "retracted_count": int(retracted_count),
            "seg_reset_ver": int(seg_reset_ver),
            "role": actor["role"],
        }

    @staticmethod
    def _is_meeting_local_only_active(meeting) -> bool:
        if not isinstance(meeting, dict):
            return False
        info = meeting.get("local_only")
        if info is True or meeting.get("local_only_mode") is True:
            return True
        if isinstance(info, dict) and (
            info.get("active") is True
            or info.get("state") in {"local_only", "stopping", "pending_verification"}
        ):
            return True
        perms = meeting.get("permissions")
        return bool(isinstance(perms, dict) and perms.get("local_only") is True)

    @staticmethod
    def _has_unapproved_local_only_segments(meeting) -> bool:
        if not isinstance(meeting, dict):
            return False
        info = meeting.get("local_only")
        if not isinstance(info, dict):
            return False
        if info.get("allow_post_meeting_restricted_segments") is True:
            return False
        return bool(
            info.get("restricted_segment_ids")
            or info.get("restricted_seq_ranges")
            or info.get("has_resumed_from_local_only")
        )

    @staticmethod
    def _is_local_only_restricted_segment(meeting, segment) -> bool:
        if not isinstance(segment, dict):
            return False
        if segment.get("local_only_restricted") is True:
            if isinstance(meeting, dict) and (meeting.get("local_only") or {}).get("allow_post_meeting_restricted_segments") is True:
                return False
            return True
        if not isinstance(meeting, dict):
            return False
        info = meeting.get("local_only")
        if not isinstance(info, dict) or info.get("allow_post_meeting_restricted_segments") is True:
            return False
        sid = segment.get("segment_id") or segment.get("id")
        if sid and sid in set(info.get("restricted_segment_ids") or ()):
            return True
        seq = segment.get("event_seq")
        if type(seq) is int:
            for item in info.get("restricted_seq_ranges") or ():
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    lo, hi = item
                    if type(lo) is int and seq >= lo and (hi is None or (type(hi) is int and seq <= hi)):
                        return True
        if info.get("has_resumed_from_local_only") is True:
            active_text_gen = int(info.get("text_model_resume_gen") or 0)
            if active_text_gen <= 0:
                return True
            allowed_sids = set(info.get("text_model_sendable_segment_ids") or ())
            if "created_after_resume" in segment or "resume_gen" in segment or "allowed_for_text_model" in segment:
                if not (
                    segment.get("created_after_resume") is True
                    and int(segment.get("resume_gen") or 0) == active_text_gen
                    and segment.get("allowed_for_text_model") is True
                ):
                    return True
            elif sid:
                if sid not in allowed_sids:
                    return True
            else:
                return True
        return False

    def set_meeting_display_shared(self, principal, mid, display_shared: bool):
        next_val = bool(display_shared)
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] not in {"deleting", "delete_failed"}, "会议正在删除，无法切换展示模式", 409)
            changed = bool(m.get("display_shared")) != next_val
            m["display_shared"] = next_val
            retracted_ids = []
            if next_val:
                retracted_ids = self.business_memory._retract_meeting_reminders_in(
                    db, m["project_id"], m, reason="display_shared",
                )
            if changed or retracted_ids:
                self._save(db, m)
                self.business_memory._bump_bm_epoch(db)
                with self._ephemeral_lock:
                    self._q_version += 1
                    self._ephemeral_q_seq[mid] = self._ephemeral_q_seq.get(mid, 0) + 1
                    self._bump_ephemeral(mid)
        return {
            "meeting_id": mid,
            "display_shared": next_val,
            "retracted_reminder_ids": retracted_ids,
        }

    @staticmethod
    def encode_delta_cursor(cursor):
        return urlencode([
            ("boot", cursor["boot"]),
            ("ext", cursor["ext"]),
            ("since_seq", cursor["since_seq"]),
            ("since_ev_seq", cursor["since_ev_seq"]),
            ("db_seg_count", cursor["db_seg_count"]),
            ("q_ver", cursor["q_ver"]),
            ("d_ver", cursor["d_ver"]),
            ("m_ver", cursor["m_ver"]),
            ("interim_seq", cursor["interim_seq"]),
            ("rev_epoch", cursor["rev_epoch"]),
            ("retracted_count", cursor["retracted_count"]),
            ("seg_reset_ver", cursor["seg_reset_ver"]),
            ("role", cursor["role"]),
            ("basis", cursor.get("basis", "")),
        ])

    def _project_snapshot_access(self, db, m, actor, *, display_shared=False, bm_config=None):
        if "post_minutes" in m and actor["role"] == "owner":
            from live.post_minutes import authorized
            m["post_minutes"] = {"enabled": authorized(self, db, m, actor["id"])}
        # Ordinary snapshots only use the public revision hints. The document
        # itself is read on the fenced, owner-only minutes route.
        summary = m.get("summary") or {}
        if (actor["role"] == "owner" and summary.get("has_result")
                and (summary.get("document_revision") or summary.get("minutes_v2_revision")
                     or summary.get("minutes_v2_requested"))
                and any(not row.get("withdrawn") for row in self._summary_revisions(db, m["id"]))):
            m["summary"] = {**summary, "legacy_revisions": True}
        permissions = m.get("permissions") or {}
        if permissions.get("search") and not self.meeting_search_allowed(db, m):
            m["permissions"] = permissions = {**permissions, "search": False, "auto_search": False,
                                              "search_recipient_changed": True}
        if permissions.get("model") and (not has_consent_receipt(m) or (
                self.capabilities.get("model_enabled") and not self.meeting_model_allowed(db, m))):
            m["permissions"] = {**permissions, "model": False, "auto_summary": False, "model_recipient_changed": True}
        if display_shared:
            m["title"] = "当前会议（共享展示）"
            m["directory"] = ""
            if actor["role"] == "owner":
                m["continuity"] = self.business_memory.snapshot_continuity_in(
                    db, m, actor, display_shared=True, config=bm_config,
                )
        elif actor["role"] == "owner" and self.business_memory.should_attach_snapshot_continuity(
            db, m["project_id"], config=bm_config,
        ):
            m["continuity"] = self.business_memory.snapshot_continuity_in(
                db, m, actor, display_shared=False, config=bm_config,
            )

    def _prepare_meeting_for_snapshot(self, db, raw_meeting, actor):
        m = self._hydrate_meeting_summary(db, raw_meeting)
        with self._ephemeral_lock:
            lvl = self._ephemeral_levels.get(m["id"])
        if lvl and self._capture_accepts_level(m) and lvl[0] >= m["capture"].get("updated_at", 0):
            m["capture"] = {**m["capture"], "updated_at": lvl[0], "level": lvl[1]}
        prep_cfg = (
            self.business_memory._config(db, m["project_id"])
            if actor["role"] == "owner" and self.business_memory._memory_evolution_enabled()
            else None
        )
        self._project_snapshot_access(
            db, m, actor,
            display_shared=bool(raw_meeting.get("display_shared")),
            bm_config=prep_cfg,
        )
        return self._redact_meeting_for_role(m, actor["role"])

    def _apply_snapshot_display_shared(self, db, prepared_m, raw_meeting, actor, *, bm_config=None):
        prepared_m["title"] = "当前会议（共享展示）"
        prepared_m["directory"] = ""
        if actor["role"] == "owner":
            prepared_m["continuity"] = self.business_memory.snapshot_continuity_in(
                db, raw_meeting, actor, display_shared=True, config=bm_config,
            )
        return prepared_m

    def snapshot(self, principal, mid, *, include_document_content=True, flush_archive=True,
                 cursor_out=None, extra_caps_sig="", display_shared=False):
        # Never publish while holding the reader used to authorize the request.
        # Passive UI refreshes must not turn bursts of notes into N file writes.
        self.store.sync_external_version()
        for attempt in range(2):
            with self.store.read_transaction() as db:
                raw = self._meeting(db, principal, mid)
                actor = self.store._acl(db, principal, raw["project_id"])
                flush = (
                    flush_archive and not attempt and actor["role"] == "owner"
                    and self._pending_import_reading(raw)
                )
                if not flush:
                    return self._snapshot_in(
                        db, principal, mid, raw, actor, include_document_content,
                        cursor_out=cursor_out, extra_caps_sig=extra_caps_sig,
                        display_shared=display_shared,
                    )
            self._flush_pending_transcript_archive(mid, force_reading=True)

    def snapshot_delta(self, principal, mid, *, include_document_content=False, flush_archive=True,
                       cursor=None, extra_caps_sig="", display_shared=False):
        self.store.sync_external_version()
        for attempt in range(2):
            with self.store.read_transaction() as db:
                raw = self._meeting(db, principal, mid)
                actor = self.store._acl(db, principal, raw["project_id"])
                flush = (
                    flush_archive and not attempt and actor["role"] == "owner"
                    and self._pending_import_reading(raw)
                )
                if not flush:
                    return self._snapshot_delta_in(
                        db, principal, mid, raw, actor, include_document_content,
                        cursor=cursor, extra_caps_sig=extra_caps_sig,
                        display_shared=display_shared,
                    )
            self._flush_pending_transcript_archive(mid, force_reading=True)

    def _snapshot_delta_in(self, db, principal, mid, raw_meeting, actor, include_document_content,
                           *, cursor, extra_caps_sig, display_shared=False):
        def _full_reset():
            cbox = {}
            full = self._snapshot_in(
                db, principal, mid, raw_meeting, actor, include_document_content,
                cursor_out=cbox, extra_caps_sig=extra_caps_sig,
                display_shared=display_shared,
            )
            return {**full, "delta": False, "delta_cursor": cbox}

        if not isinstance(cursor, dict):
            return _full_reset()
        required = ("boot", "ext", "since_seq", "db_seg_count", "q_ver", "d_ver", "m_ver",
                    "rev_epoch", "retracted_count", "seg_reset_ver", "role")
        if any(cursor.get(k) is None for k in required):
            return _full_reset()

        retracted_count = db.execute(
            "SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.retracted'",
            (mid,),
        ).fetchone()[0]
        db_stats = db.execute(
            """SELECT COUNT(*), COALESCE(MAX(event_seq), 0),
                      SUM(CASE WHEN type='transcript.interim' THEN 1 ELSE 0 END)
               FROM wb_segment_meta WHERE meeting_id=? AND type!='transcript.retracted'""",
            (mid,),
        ).fetchone()
        db_visible_count = int(db_stats[0] or 0)
        max_durable_seq = int(db_stats[1] or 0)
        legacy_db_interims = int(db_stats[2] or 0)
        eff_display_shared = bool(display_shared or raw_meeting.get("display_shared"))
        bm_config = (
            self.business_memory._config(db, raw_meeting["project_id"])
            if actor["role"] == "owner" and self.business_memory._memory_evolution_enabled()
            else None
        )
        current_cursor = self._build_delta_cursor(
            mid, raw_meeting, actor,
            max_durable_seq=max_durable_seq,
            db_visible_count=db_visible_count,
            retracted_count=retracted_count,
            extra_caps_sig=extra_caps_sig,
            db=db,
            bm_config=bm_config,
            display_shared=eff_display_shared,
        )

        # Fail-safe reset checks: any mismatch or non-monotonic history forces a full snapshot.
        since_seq = cursor["since_seq"]
        req_db_seg_count = cursor["db_seg_count"]
        if (
            cursor["boot"] != current_cursor["boot"]
            or cursor["ext"] != current_cursor["ext"]
            or cursor["role"] != current_cursor["role"]
            or cursor["rev_epoch"] != current_cursor["rev_epoch"]
            or cursor["retracted_count"] != current_cursor["retracted_count"]
            or cursor["seg_reset_ver"] != current_cursor["seg_reset_ver"]
            or legacy_db_interims > 0
            or since_seq < 0
            or since_seq > max(raw_meeting.get("seq", 0), max_durable_seq)
            or req_db_seg_count < 0
            or req_db_seg_count > db_visible_count
        ):
            return _full_reset()

        new_meta = db.execute(
            """SELECT id, event_seq FROM wb_segment_meta
               WHERE meeting_id=? AND type!='transcript.retracted' AND event_seq > ?
               ORDER BY event_seq ASC, id ASC LIMIT ?""",
            (mid, since_seq, TRANSCRIPT_PAGE_SIZE + 1),
        ).fetchall()
        if len(new_meta) > TRANSCRIPT_PAGE_SIZE or req_db_seg_count + len(new_meta) != db_visible_count:
            return _full_reset()

        if new_meta:
            new_ids = [r[0] for r in new_meta]
            placeholders = ",".join("?" for _ in new_ids)
            by_id = {
                row[0]: json.loads(row[1])
                for row in db.execute(
                    f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                    new_ids,
                )
            }
            segments_append = [self._public_utterance(by_id[sid]) for sid in new_ids if sid in by_id]
        else:
            segments_append = []

        live_interims, ephem_new_count = self._live_ephemeral_interims_in(db, mid, raw_meeting["state"])
        public_interims = [self._public_utterance(s) for s in live_interims]

        # Exact has_more / next_before for the combined 120-segment window.
        total_visible = db_visible_count + ephem_new_count
        first_window_seq = None
        if total_visible > TRANSCRIPT_PAGE_SIZE:
            # An interim keeps its original event position as the other
            # microphone advances. Only read the durable IDs near the cutoff:
            # all earlier (newer) rows in DESC order fit even with every interim.
            offset = max(0, TRANSCRIPT_PAGE_SIZE - 1 - len(public_interims))
            rows = db.execute(
                """SELECT event_seq, id FROM wb_segment_meta
                   WHERE meeting_id=? AND type='transcript.final'
                   ORDER BY event_seq DESC, id DESC LIMIT ? OFFSET ?""",
                (mid, TRANSCRIPT_PAGE_SIZE + 1 - offset, offset),
            )
            boundary = [(seq, key, True) for seq, key in rows]
            boundary.extend((s["event_seq"], mid + ":" + s["id"], False) for s in public_interims)
            boundary.sort(reverse=True)
            cut = TRANSCRIPT_PAGE_SIZE - offset
            older_seq = next((seq for seq, _, final in boundary[cut:] if final), None)
            if older_seq is not None:
                # /segments?before= is exclusive. A durable final can share
                # its sequence with the first, provisional, row in the window.
                first_window_seq = max(boundary[cut - 1][0], older_seq + 1)
        has_earlier = first_window_seq is not None

        q_changed = cursor["q_ver"] != current_cursor["q_ver"]
        d_changed = cursor["d_ver"] != current_cursor["d_ver"]
        m_changed = cursor["m_ver"] != current_cursor["m_ver"]
        req_m_parts = str(cursor["m_ver"]).split(":", 1)
        cur_m_parts = str(current_cursor["m_ver"]).split(":", 1)
        c_changed = (len(req_m_parts) < 2 or req_m_parts[1] != cur_m_parts[1])

        delta = {
            "delta": True,
            "delta_cursor": current_cursor,
            "server_time": time.time(),
            "segments_append": segments_append,
            "interims": public_interims,
            "interims_replace": True,
            "segment_count": total_visible,
            "transcript_page_patch": {
                "has_more": has_earlier,
                "next_before": first_window_seq,
                "revision_epoch": raw_meeting.get("transcript_revision_epoch", 0),
            },
        }

        raw_meeting_for_feishu = dict(raw_meeting) if (q_changed and actor["role"] == "owner") else None

        if m_changed:
            prepared_m = self._prepare_meeting_for_snapshot(db, dict(raw_meeting), actor)
            if eff_display_shared:
                self._apply_snapshot_display_shared(db, prepared_m, raw_meeting, actor, bm_config=bm_config)
            delta["meeting"] = prepared_m
            delta["output_directory"] = (
                "共享展示已隐藏"
                if eff_display_shared
                else (
                    str(Path(raw_meeting["output_root"]) / raw_meeting["directory"])
                    if raw_meeting["directory"]
                    else "已按期限清理"
                )
            )
            if c_changed:
                delta["capabilities"] = self._public_capabilities(actor)
        else:
            with self._ephemeral_lock:
                lvl = self._ephemeral_levels.get(mid)
            if lvl and self._capture_accepts_level(raw_meeting) and lvl[0] >= raw_meeting["capture"].get("updated_at", 0):
                delta["capture_patch"] = {"updated_at": lvl[0], "level": lvl[1]}

        questions = None
        raw_questions_for_feishu = None
        if q_changed:
            questions = sorted(self._items(db, "wb_question", mid), key=lambda q: q["created_at"])
            raw_questions_for_feishu = ({q["id"]: dict(q) for q in questions}
                                        if actor["role"] == "owner" else None)
            bm_memo = None
            for question in questions:
                self._apply_ephemeral_question(question, consume=False)
                if not include_document_content and isinstance(question.get("result"), dict) and question["result"].get("sources"):
                    res = question["result"]
                    if any("text" in s for s in res["sources"]):
                        question["result"] = {**res, "sources": [{k: v for k, v in s.items() if k != "text"} for s in res["sources"]]}
                if question.get("memory_used"):
                    selection = question["memory_used"]
                    if actor["role"] == "owner" and not eff_display_shared:
                        if bm_memo is None:
                            bm_memo = self.business_memory._new_memo()
                        if bm_config is None:
                            bm_config = self.business_memory._config(db, raw_meeting["project_id"])
                        question["memory_used"] = self.business_memory.public_entries(
                            db, raw_meeting["project_id"], selection, config=bm_config, memo=bm_memo
                        )
                    else:
                        question["memory_used"] = []
                if actor["role"] != "owner":
                    question.pop("summary_term_correction", None)
            self._snapshot_failure_diagnostics(db, mid, questions)
            delta["questions"] = questions

        docs = None
        if d_changed:
            if include_document_content:
                docs = self._items(db, "wb_document", mid)
            else:
                docs = [
                    {"id": r[0], "meeting_id": r[1], "question_id": r[2], "question_version": r[3],
                     "state": r[4], "basis_stale": bool(r[5]), "path": r[6], "hash": r[7], "created_at": r[8]}
                    for r in db.execute(
                        "SELECT id, meeting_id, question_id, question_version, state, basis_stale, path, hash, created_at FROM wb_document_meta WHERE meeting_id=?",
                        (mid,),
                    )
                ]
            delta["documents"] = docs

        if q_changed or d_changed:
            if questions is not None:
                counts = dict(Counter(q["state"] for q in questions))
            else:
                counts = {
                    r[0]: int(r[1])
                    for r in db.execute(
                        "SELECT state, COUNT(*) FROM wb_question_meta WHERE meeting_id=? GROUP BY state",
                        (mid,),
                    )
                }
            if docs is not None:
                counts["documents"] = sum(d["state"] == "saved" for d in docs)
            else:
                counts["documents"] = db.execute(
                    "SELECT COUNT(*) FROM wb_document_meta WHERE meeting_id=? AND state='saved'",
                    (mid,),
                ).fetchone()[0]
            delta["counts"] = counts

        if q_changed:
            cursor_seq = raw_meeting["coordinator_cursor"]
            ap_agg = db.execute(
                """SELECT SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq<=? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq>? THEN text_len ELSE 0 END)
                   FROM wb_segment_meta WHERE meeting_id=?""",
                (cursor_seq, cursor_seq, mid),
            ).fetchone()
            final_total = int(ap_agg[0] or 0)
            processed = int(ap_agg[1] or 0)
            pending_chars = int(ap_agg[2] or 0)
            recovery = self.detection_task_snapshot(db, raw_meeting, questions=questions)
            dismissed = sum(t["state"] == "dismissed" for t in self._detection_tasks(db, mid))
            delta["detection_tasks"] = recovery
            delta["automation_progress"] = {
                "processed": processed,
                "pending": final_total - processed,
                "pending_characters": pending_chars,
                "strategy": "import" if raw_meeting.get("input_kind") == "audio_file" else "live",
                "recovering": sum(t["state"] in {"pending", "running"} for t in recovery),
                "needs_review": sum(t["state"] == "needs_review" for t in recovery),
                "dismissed": dismissed,
                "complete": processed == final_total and not recovery and not dismissed,
                "held_questions": sum(self._automation_held(raw_meeting, q) for q in questions),
            }
            delta["speech_gaps"] = self._speech_gaps(db, raw_meeting)
            activity = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 40",
                (mid,),
            )][::-1]
            if actor["role"] != "owner":
                activity = [ev for ev in activity if not str(ev.get("type", "")).startswith("claim_audit.")]
            delta["activity"] = activity
            if actor["role"] == "owner":
                try:
                    feishu_pending = project_meeting_pending(
                        db, raw_meeting_for_feishu, raw_questions_for_feishu,
                        sync=getattr(self, "feishu_sync", None),
                    )
                    feishu_status = "ok"
                except Exception:
                    feishu_pending = {}
                    feishu_status = "unknown"
                    with self._ephemeral_lock:
                        self._ephemeral_q_seq[mid] = self._ephemeral_q_seq.get(mid, 0) + 1
                        self._bump_ephemeral(mid)
                delta["feishu_pending_status"] = feishu_status
                delta["feishu_pending_by_question"] = feishu_pending
        elif m_changed:
            # Pure transcript.final path: lightweight incremental activity & automation_progress patch.
            cursor_seq = raw_meeting["coordinator_cursor"]
            ap_agg = db.execute(
                """SELECT SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq<=? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq>? THEN text_len ELSE 0 END)
                   FROM wb_segment_meta WHERE meeting_id=?""",
                (cursor_seq, cursor_seq, mid),
            ).fetchone()
            final_total = int(ap_agg[0] or 0)
            processed = int(ap_agg[1] or 0)
            pending_chars = int(ap_agg[2] or 0)
            delta["automation_progress_patch"] = {
                "processed": processed,
                "pending": final_total - processed,
                "pending_characters": pending_chars,
                "all_processed": processed == final_total,
            }
            since_ev_seq = cursor.get("since_ev_seq")
            if since_ev_seq is None:
                since_ev_seq = since_seq
            new_activity = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE meeting=? AND seq>? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 40",
                (mid, since_ev_seq),
            )][::-1]
            if actor["role"] != "owner":
                new_activity = [ev for ev in new_activity if not str(ev.get("type", "")).startswith("claim_audit.")]
            if new_activity:
                delta["activity_append"] = new_activity
        return delta

    def _snapshot_in(self, db, principal, mid, raw_meeting, actor, include_document_content,
                     *, cursor_out=None, extra_caps_sig="", display_shared=False):
        raw_meeting_for_feishu = dict(raw_meeting) if actor["role"] == "owner" else None
        m = self._hydrate_meeting_summary(db, raw_meeting)
        with self._ephemeral_lock:
            lvl = self._ephemeral_levels.get(mid)
        if lvl and self._capture_accepts_level(m) and lvl[0] >= m["capture"].get("updated_at", 0):
            m["capture"] = {**m["capture"], "updated_at": lvl[0], "level": lvl[1]}
        tail_meta = db.execute(
            """SELECT id, event_seq FROM wb_segment_meta
               WHERE meeting_id=? AND type!='transcript.retracted'
               ORDER BY event_seq DESC, id DESC LIMIT ?""",
            (mid, TRANSCRIPT_PAGE_SIZE),
        ).fetchall()
        max_durable_seq = int(tail_meta[0][1]) if tail_meta else 0
        if tail_meta:
            tail_ids = [r[0] for r in reversed(tail_meta)]
            placeholders = ",".join("?" for _ in tail_ids)
            by_id = {
                row[0]: json.loads(row[1])
                for row in db.execute(
                    f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                    tail_ids,
                )
            }
            segments = [self._public_utterance(by_id[sid]) for sid in tail_ids if sid in by_id]
        else:
            tail_ids, segments = [], []
        live_interims, ephem_new_count = self._live_ephemeral_interims_in(db, mid, m["state"])
        if live_interims:
            interim_by_id = {s["id"]: self._public_utterance(s) for s in live_interims}
            merged = [interim_by_id.pop(s["id"], s) for s in segments]
            if interim_by_id:
                merged.extend(interim_by_id.values())
            merged.sort(key=lambda s: (s["event_seq"], mid + ":" + s["id"]))
            segments = merged[-TRANSCRIPT_PAGE_SIZE:]
        cursor_seq = m["coordinator_cursor"]
        if len(segments) == TRANSCRIPT_PAGE_SIZE and segments:
            first_seq = segments[0]["event_seq"]
            first_id = mid + ":" + segments[0]["id"]
            agg = db.execute(
                """SELECT SUM(CASE WHEN type!='transcript.retracted' THEN 1 ELSE 0 END),
                          MAX(CASE WHEN type='transcript.final' AND (event_seq<? OR (event_seq=? AND id<?))
                                   THEN event_seq + 1 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq<=? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq>? THEN text_len ELSE 0 END)
                   FROM wb_segment_meta WHERE meeting_id=?""",
                (first_seq, first_seq, first_id, cursor_seq, cursor_seq, mid),
            ).fetchone()
        else:
            agg = db.execute(
                """SELECT SUM(CASE WHEN type!='transcript.retracted' THEN 1 ELSE 0 END),
                          0,
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq<=? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN type='transcript.final' AND transcript_disputed=0 AND event_seq>? THEN text_len ELSE 0 END)
                   FROM wb_segment_meta WHERE meeting_id=?""",
                (cursor_seq, cursor_seq, mid),
            ).fetchone()
        db_visible_count = int(agg[0] or 0)
        visible_count = db_visible_count + ephem_new_count
        has_earlier = bool(agg[1] and segments)
        final_total = int(agg[2] or 0)
        processed = int(agg[3] or 0)
        pending_chars = int(agg[4] or 0)
        eff_display_shared = bool(display_shared or raw_meeting.get("display_shared"))
        questions = sorted(self._items(db, "wb_question", mid), key=lambda q: q["created_at"])
        raw_questions_for_feishu = ({q["id"]: dict(q) for q in questions}
                                    if actor["role"] == "owner" else None)
        bm_memo = None
        bm_config = None
        for question in questions:
            self._apply_ephemeral_question(question, consume=False)
            if not include_document_content and isinstance(question.get("result"), dict) and question["result"].get("sources"):
                res = question["result"]
                if any("text" in s for s in res["sources"]):
                    question["result"] = {**res, "sources": [{k: v for k, v in s.items() if k != "text"} for s in res["sources"]]}
            if question.get("memory_used"):
                selection = question["memory_used"]
                if actor["role"] == "owner" and not eff_display_shared:
                    if bm_memo is None:
                        bm_memo = self.business_memory._new_memo()
                        bm_config = self.business_memory._config(db, m["project_id"])
                    question["memory_used"] = self.business_memory.public_entries(
                        db, m["project_id"], selection, config=bm_config, memo=bm_memo
                    )
                else:
                    question["memory_used"] = []
            if actor["role"] != "owner":
                question.pop("summary_term_correction", None)
        self._snapshot_failure_diagnostics(db, mid, questions)
        if include_document_content:
            docs = self._items(db, "wb_document", mid)
        else:
            docs = [
                {"id": r[0], "meeting_id": r[1], "question_id": r[2], "question_version": r[3],
                 "state": r[4], "basis_stale": bool(r[5]), "path": r[6], "hash": r[7], "created_at": r[8]}
                for r in db.execute(
                    "SELECT id, meeting_id, question_id, question_version, state, basis_stale, path, hash, created_at FROM wb_document_meta WHERE meeting_id=?",
                    (mid,),
                )
            ]
        activity = [json.loads(r[0]) for r in db.execute("SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 40", (mid,))][::-1]
        if actor["role"] != "owner":
            activity = [ev for ev in activity if not str(ev.get("type", "")).startswith("claim_audit.")]
        counts = dict(Counter(q["state"] for q in questions))
        counts["documents"] = sum(d["state"] == "saved" for d in docs)
        recovery = self.detection_task_snapshot(db, m, questions=questions)
        dismissed = sum(t['state'] == 'dismissed' for t in self._detection_tasks(db, mid))
        retracted_rows = db.execute(
            "SELECT id FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.retracted'",
            (mid,),
        ).fetchall()
        retracted_ids = [r[0].split(":", 1)[1] if ":" in r[0] else r[0] for r in retracted_rows]
        if (
            bm_config is None
            and actor["role"] == "owner"
            and (eff_display_shared or self.business_memory._memory_evolution_enabled())
        ):
            bm_config = self.business_memory._config(db, m["project_id"])
        if cursor_out is not None:
            max_ev_seq = int(activity[-1]["seq"]) if activity and isinstance(activity[-1].get("seq"), int) else None
            cursor_out.update(self._build_delta_cursor(
                mid, m, actor,
                max_durable_seq=max_durable_seq,
                db_visible_count=db_visible_count,
                retracted_count=len(retracted_ids),
                max_event_seq=max_ev_seq,
                extra_caps_sig=extra_caps_sig,
                db=db,
                bm_config=bm_config,
                display_shared=eff_display_shared,
            ))
        self._project_snapshot_access(db, m, actor, display_shared=eff_display_shared, bm_config=bm_config)
        m = self._redact_meeting_for_role(m, actor["role"])
        out_dir_str = (
            "共享展示已隐藏"
            if eff_display_shared
            else (str(Path(m["output_root"]) / m["directory"]) if m["directory"] else "已按期限清理")
        )
        payload = {"server_time": time.time(), "meeting": m, "segments": segments,
                   "transcript_page": {"has_more": has_earlier,
                                       "next_before": max(segments[0]["event_seq"], agg[1]) if has_earlier else None,
                                       "revision_epoch": m.get('transcript_revision_epoch', 0),
                                       "changes": m.get('transcript_revision_changes', []),
                                       "retracted_ids": retracted_ids},
                   "segment_count": visible_count,
                   "questions": questions, "documents": docs,
                   "detection_tasks": recovery,
                   "automation_progress": {"processed": processed, "pending": final_total - processed,
                                           "pending_characters": pending_chars,
                                           "strategy": "import" if m.get("input_kind") == "audio_file" else "live",
                                           "recovering": sum(t['state'] in {'pending', 'running'} for t in recovery),
                                           "needs_review": sum(t['state'] == 'needs_review' for t in recovery),
                                           "dismissed": dismissed,
                                           "complete": processed == final_total and not recovery and not dismissed,
                                           "held_questions": sum(self._automation_held(m, q) for q in questions)},
                   "activity": activity, "speech_gaps": self._speech_gaps(db, m),
                   "counts": counts, "capabilities": self._public_capabilities(actor),
                   "output_directory": out_dir_str}
        if actor["role"] == "owner":
            try:
                feishu_pending = project_meeting_pending(
                    db, raw_meeting_for_feishu, raw_questions_for_feishu,
                    sync=getattr(self, "feishu_sync", None),
                )
                feishu_status = "ok"
            except Exception:
                feishu_pending = {}
                feishu_status = "unknown"
                with self._ephemeral_lock:
                    self._ephemeral_q_seq[mid] = self._ephemeral_q_seq.get(mid, 0) + 1
                    self._bump_ephemeral(mid)
            payload["feishu_pending_status"] = feishu_status
            payload["feishu_pending_by_question"] = feishu_pending
        return payload

    @staticmethod
    def _utterance_payload(segment):
        return {key: value for key, value in segment.items()
                if not key.startswith("relisten_") and key != "interim_payload"}

    @staticmethod
    def _is_typed_utterance(segment):
        # /utterances reuses the audio envelope. Only that path removes the
        # required occurrence clock; an epoch name alone isn't proof of origin.
        return (segment.get("capture_epoch") == "manual" and segment.get("source") == "microphone"
                and segment.get("audio_start_ms") == segment.get("audio_end_ms") == 0
                and "occurred_at" not in segment)

    @classmethod
    def _public_utterance(cls, segment):
        # Keep stored events unchanged for retries and revision-bound evidence.
        payload = cls._utterance_payload(segment)
        if cls._is_typed_utterance(segment):
            payload["source"] = "manual"
        return payload

    def _snapshot_failure_diagnostics(self, db, mid, questions):
        legacy = [q for q in questions if q["state"] in {"failed", "outcome_unknown"}
                  and (not q.get("error_details") or (not q["error_details"].get("response") and any(i.get("code") == "output_incomplete" for i in q["error_details"].get("issues", []))))]
        if not legacy:
            return
        ledger_path = self.store.path.with_name("model-usage.sqlite3").resolve()
        try:
            ledger_mtime = ledger_path.stat().st_mtime_ns
        except OSError:
            ledger_mtime = 0
        uncached = []
        for q in legacy:
            cache_key = (q["id"], q.get("version"), q.get("generation"), q.get("state"), q.get("updated_at"), ledger_mtime)
            cached = self._legacy_failure_cache.get(cache_key)
            if cached is not None:
                details, err_msg = cached
                q.update(error_details=dict(details), error=err_msg)
            else:
                uncached.append((q, cache_key))
        if not uncached:
            return
        events = [json.loads(r[0]) for r in db.execute("SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') AND json_extract(data,'$.type') IN ('research.failed','research.started','research.searching','research.synthesizing') ORDER BY seq", (mid,))]
        uncached_qids = {q["id"] for q, _ in uncached}
        synth_times = [
            e["received_at"]
            for e in events
            if e.get("type") == "research.synthesizing"
            and e.get("payload", {}).get("question_id") in uncached_qids
            and isinstance(e.get("received_at"), (int, float))
        ]
        ledger = (
            read_historical_ledger(ledger_path, windows=[(t - 0.05, t + 0.15) for t in synth_times])
            if synth_times else []
        )
        for q, cache_key in uncached:
            details = historical_question_details(q, events, ledger)
            if details is None and q.get("error_details"):
                details = output_presentation(q["error_details"])
            if details is None:
                previous = next((e for e in reversed(events) if e["payload"].get("question_id") == q["id"] and e["type"] != "research.failed"), None)
                stage = previous["type"].removeprefix("research.") if previous else "detecting"
                details = {**request_details("unknown_outcome"), "stage": stage, "provenance": "legacy_incomplete"}
            err_msg = failure_message(details)
            if len(self._legacy_failure_cache) >= 512:
                self._legacy_failure_cache.clear()
            self._legacy_failure_cache[cache_key] = (dict(details), err_msg)
            q.update(error_details=details, error=err_msg)

    def _check_audio_import(self, db, project_id, audio_digest, *, target=None):
        # A preflight neither reserves the digest nor grants consent. Registration
        # always repeats this check with the file supplied by the desktop host.
        if target is not None:
            require(target.get("input_kind") == "audio_file" and target["state"] == "active",
                    "请先创建音频导入会议", 409)
            require(not target.get("audio_import"), "本会议已有导入记录，请新建一次导入，避免重复转写", 409)
        if audio_digest:
            require(not self._audio_source(db, project_id, audio_digest, skip=target["id"] if target else None),
                    "同一份录音已有会议，请在原会议重新转写", 409)

    def begin_import(self, principal, mid, value):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            self._check_audio_import(db, m["project_id"], value.audio_digest, target=m)
            require(value.file_name.strip() and not any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in value.file_name), "音频名称无效", 400)
            speech = self._configured_speech(m, value.provider, 'file', ['file'], value.settings_revision) if value.settings_revision is not None or value.provider not in LOCAL_SPEECH_PROVIDERS else {'provider': value.provider}
            if value.provider not in LOCAL_SPEECH_PROVIDERS:
                require(value.audio_digest and m["speech_authorization"].get("audio_digest") == value.audio_digest,
                        "音频已变化，请重新确认上传文件", 409)
            if value.provider == "qwen_local":
                from live.transcript_refiner import collect_speech_hotwords
                speech = {**speech, "hotwords": collect_speech_hotwords(self, db, m, limit=40, max_bytes=400)}
            time_fields = {"occurred_at", "time_source", "time_trusted", "time_precision"} & value.model_fields_set
            if time_fields:
                time_meta = resolve_meeting_time(
                    occurred_at=value.occurred_at,
                    time_source=value.time_source,
                    time_trusted=value.time_trusted,
                    time_precision=value.time_precision,
                    input_kind="audio_file",
                    explicit_fields=time_fields,
                )
                created_at = m["created_at"]
                m.update(**time_meta, created_at=created_at)
            m["audio_import"] = {
                **value.model_dump(exclude={
                    "settings_revision", "occurred_at", "time_source", "time_trusted", "time_precision",
                }),
                **speech,
                "state": "processing", "processed_ms": 0, "started_at": time.time(),
            }
            from pathlib import Path
            extension = Path(value.file_name).suffix.lower()
            require(extension in {".wav", ".m4a", ".mp3", ".aiff", ".aif", ".caf", ".flac"}, "音频格式不支持", 400)
            original = f"{m['directory']}/01-原始音频-{value.import_id}{extension}"
            m["audio_import"]["original_path"] = original
            m.setdefault("recordings", []).append({"id": value.import_id + ":file", "epoch": value.import_id,
                "source": "file", "path": original, "state": "copying", "started_at": time.time(), "duration_ms": value.duration_ms})
            m["capture"] = {"status": "importing", "source": "file", "updated_at": time.time()}
            self._event(db, m, "import.started", {"file_name": value.file_name})
            self._save(db, m)
            return m

    def _audio_source(self, db, project, fingerprint, *, skip=None):
        row = db.execute("""SELECT data FROM records INDEXED BY idx_wb_m_audio_digest
            WHERE kind='wb_meeting' AND id != ?
            AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.audio_import.audio_digest')=?
            AND json_extract(data,'$.audio_import.audio_digest') IS NOT NULL
            AND json_extract(data,'$.state') IN ('active','ended')
            AND (json_extract(data,'$.audio_import.original_state')='saved'
                 OR json_extract(data,'$.audio_import.state')='processing')
            ORDER BY coalesce(json_extract(data,'$.audio_import.original_state')='saved',0) DESC, id LIMIT 1""",
            (skip or "", project, fingerprint)).fetchone()
        return json.loads(row[0]) if row else None

    def audio_source(self, principal, fingerprint):
        require(len(fingerprint) == 64 and all(c in "0123456789abcdef" for c in fingerprint), "录音标识无效", 400)
        with self.store.read_transaction() as db:
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            source = self._audio_source(db, project, fingerprint)
            return {"meeting_id": source["id"], "title": source["title"]} if source else {}

    def begin_retranscription(self, principal, mid, value):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"agent"})
            original = meeting.get("audio_import", {})
            require(meeting["state"] in RESEARCH_MEETING_STATES and original.get("state") != "processing"
                    and original.get("original_path") and original.get("original_state") == "saved",
                    "需先有已保存的原始录音", 409)
            require(meeting.get("audio_retranscription", {}).get("state") != "processing",
                    "本场已在重新转写", 409)
            require(value.provider in LOCAL_SPEECH_PROVIDERS and value.audio_digest, "请使用本机语音模型重新转写", 409)
            require(not original.get("audio_digest") or original["audio_digest"] == value.audio_digest,
                    "录音与本场原音频不同", 409)
            require(value.duration_ms == original["duration_ms"] and value.bytes == original["bytes"]
                    and value.import_id != original["import_id"], "录音或版本信息不匹配", 409)
            self._clear_retranscription(db, mid)
            retrans_job = {
                "import_id": value.import_id, "state": "processing", "provider": value.provider,
                "duration_ms": value.duration_ms, "original_path": original["original_path"],
                "audio_digest": value.audio_digest, "processed_ms": 0,
                "base_epoch": meeting.get("transcript_revision_epoch", 0),
            }
            if value.provider == "qwen_local":
                from live.transcript_refiner import collect_speech_hotwords
                retrans_job["hotwords"] = collect_speech_hotwords(self, db, meeting, limit=40, max_bytes=400)
            meeting["audio_retranscription"] = retrans_job
            self._save(db, meeting)
            return meeting

    def _drop_retrans_token_cache(self, mid):
        with self._ephemeral_lock:
            for key in [k for k in self._retrans_token_cache if k[0] == mid]:
                self._retrans_token_cache.pop(key, None)

    def _clear_retranscription(self, db, mid):
        db.execute("DELETE FROM records WHERE kind='wb_retranscript' AND id>? AND id<?", (mid + ":", mid + ";"))
        self._drop_retrans_token_cache(mid)

    def _stage_retranscription(self, db, meeting, value, data):
        job = meeting["audio_retranscription"]
        require(job["state"] == "processing" and value.provider in {None, job.get("provider", "apple_local")},
                "不是当前本机重转写任务", 409)
        if value.type.startswith("transcript."):
            if value.provider == "qwen_local" and value.text:
                from live.transcript_refiner import (
                    _extract_allowed_model_tokens,
                    collect_speech_hotwords,
                    normalize_qwen_transcript,
                )
                cache_key = (
                    meeting["id"],
                    job.get("import_id"),
                    meeting.get("transcript_revision_epoch", 0),
                    self.capabilities.get("settings_revision", 0),
                )
                with self._ephemeral_lock:
                    entry = self._retrans_token_cache.get(cache_key)
                    if entry is None:
                        if len(self._retrans_token_cache) >= 16:
                            self._retrans_token_cache.clear()
                        entry = {}
                        self._retrans_token_cache[cache_key] = entry

                def _cached_hotwords():
                    if "hotwords" not in entry:
                        entry["hotwords"] = tuple(collect_speech_hotwords(self, db, meeting))
                    return entry["hotwords"]

                def _cached_ref_tokens():
                    if "ref_tokens" not in entry:
                        tokens = _extract_allowed_model_tokens(
                            reference_texts=(
                                row.get("text", "")
                                for row in self._items(db, "wb_segment", meeting["id"])
                                if row.get("type") == "transcript.final"
                            )
                        )
                        entry["ref_tokens"] = tuple(sorted(tokens))
                    return entry["ref_tokens"]

                normalized = normalize_qwen_transcript(
                    value.text,
                    reference_texts=_cached_ref_tokens,
                    hotwords=_cached_hotwords,
                )
                if normalized != value.text:
                    value = value.model_copy(update={"text": normalized})
                    data = {**data, "text": normalized}
            require(value.audio_end_ms <= job["duration_ms"], "转写时间超出音频范围", 400)
            sid = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
            key = meeting["id"] + ":" + sid
            row = db.execute("SELECT data FROM records WHERE kind='wb_retranscript' AND id=?", (key,)).fetchone()
            if row:
                prior = json.loads(row[0])
                require(prior["revision"] < value.revision or prior == {**data, "id": sid, "segment_id": sid},
                        "重复的转写版本", 409)
            if value.type != "transcript.interim":
                self.store._put(db, "wb_retranscript", key, {**data, "id": sid, "segment_id": sid})
        elif value.type == "import.progress":
            require(value.audio_end_ms is not None and job["processed_ms"] <= value.audio_end_ms <= job["duration_ms"],
                    "无效的重新转写进度", 400)
            job["processed_ms"] = value.audio_end_ms
            self._save(db, meeting)
        return {"type": value.type, "accepted": True}

    def _finish_retranscription(self, db, meeting, principal, value):
        mid = meeting["id"]
        job = meeting["audio_retranscription"]
        require(job["state"] == "processing", "重转写已结束", 409)
        job.update(state=value.state, error=value.error)
        if value.state == "completed":
            require(job["base_epoch"] == meeting.get("transcript_revision_epoch", 0), "原话已有新版本", 409)
            after = [row for row in self._items(db, "wb_retranscript", mid) if row["type"] == "transcript.final"]
            if not after:
                job.update(state="failed", error="没有识别出有效原话，保留已有转写")
                self._clear_retranscription(db, mid)
                self._save(db, meeting)
                return
            audio_epoch = meeting["audio_import"]["import_id"]
            before = [row for row in self._items(db, "wb_segment", mid)
                      if row["type"] == "transcript.final" and row.get("capture_epoch") == audio_epoch]
            affected = []
            original = meeting["audio_import"]
            if not original.get("audio_digest"):
                original["audio_digest"] = job["audio_digest"]
            changed = False
            for group in compare_transcripts(before, after):
                old, new = group["before"], group["after"]
                if group["status"] == "same":
                    continue
                has_manual_edit = any(row.get("manually_corrected") for row in old)
                disputed = group["status"] == "disputed" or has_manual_edit or any(
                    row.get("transcript_disputed") for row in old)
                if disputed:
                    for row in old:
                        if not row.get("transcript_disputed") and not row.get("manually_corrected"):
                            alternative = new[0]["text"] if len(old) == len(new) == 1 else ""
                            self._replace_utterance(db, meeting, row, principal["id"], transcript_disputed=True,
                                                    relisten_alternative=alternative)
                            affected.append(row)
                            changed = True
                    continue
                affected.extend(old)
                changed = True
                for row in old:
                    self._replace_utterance(db, meeting, row, principal["id"], type="transcript.retracted", text="")
                for row in new:
                    self._replace_utterance(db, meeting, {**row, "capture_epoch": audio_epoch, "revision": 0,
                                                         "received_at": time.time()}, principal["id"])
            if changed:
                db.execute("PRAGMA secure_delete=ON")
                if speakers := getattr(self, "speaker_local", None):
                    speakers.reconcile_changed_audio_in(db, meeting)
                self._refresh_transcript_dependents(db, meeting, affected, reconsider=True)
                self.store.optimize_segment_fts(db, incremental=True)
            job["processed_ms"] = job["duration_ms"]
            job["disputed_count"] = sum(bool(row.get("transcript_disputed")) for row in self._items(db, "wb_segment", mid))
        self._clear_retranscription(db, mid)
        self._save(db, meeting)

    @staticmethod
    def _import_saved_seq(db, mid, import_id):
        stream_id = "file-" + import_id
        # Legacy sources may be NULL or use a different key convention. Index
        # the stream itself so every event type contributes its original watermark.
        return db.execute(
            """SELECT MAX(CAST(json_extract(data,'$.payload.seq') AS INTEGER))
               FROM events WHERE meeting=?
                 AND substr(json_extract(data,'$.payload.stream_id'),1,5)='file-'
                 AND json_extract(data,'$.payload.capture_epoch')=?
                 AND json_extract(data,'$.payload.stream_id')=?""",
            (mid, import_id, stream_id),
        ).fetchone()[0] or 0

    def resume_import(self, principal, mid, value):
        # Hash the archived copy without holding the SQLite writer lock.
        with self.store.read_transaction() as db:
            source = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, source["project_id"], {"agent"})
            original = source.get("audio_import", {})
            require(original.get("import_id") == value.import_id and original.get("original_path")
                    and original.get("audio_digest"), "无法核实原始录音，请重新导入", 409)
            archived = self.writer_for(source).path(original["original_path"])
        try:
            with archived.open("rb") as stream:
                identity = os.fstat(stream.fileno())
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            raise LiveError("无法读取归档录音，请检查原始文件", 409) from None
        require(actual == original["audio_digest"], "归档录音已变化，请恢复原始文件后再继续", 409)
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            require(m.get("input_kind") == "audio_file" and m["state"] == "active", "请先打开音频导入会议", 409)
            job = m.get("audio_import", {})
            require(job.get("import_id") == value.import_id, "不是当前音频导入任务", 409)
            require(job.get("state") in {"failed", "cancelled", "interrupted"}, "当前导入任务不需要恢复", 409)
            provider = job.get("provider")
            require(provider in {"dashscope", "deepseek"}, "本机转写任务不支持断点续传，请重新导入", 409)
            require(job.get("audio_digest") == actual and job.get("original_path") == original["original_path"],
                    "录音已更新，请重新核对", 409)
            # Revalidate the current authorized scope. The owner may have
            # reconfirmed the same meeting after changing the provider
            # settings, which gives the resumed task a new authorization
            # version and endpoint snapshot.
            speech = self._configured_speech(
                m, provider, "file", ["file"], self.provider_settings.current.revision, resume=True)
            require(m["speech_authorization"].get("audio_digest") == actual,
                    "上传授权与录音不一致，请重新确认", 409)
            recording = next((row for row in m.get("recordings", [])
                              if row.get("epoch") == value.import_id and row.get("source") == "file"), None)
            require(recording is not None and recording.get("state") in {"saved", "partial"},
                    "原始音频尚未完整保存，无法从断点继续", 409)
            path = self.writer_for(m).path(recording["path"])
            require(path.is_file() and path.stat().st_size > 0, "找不到已保存的原始音频", 409)
            current = path.stat()
            require(path == archived and os.path.samestat(identity, current)
                    and identity.st_mtime_ns == current.st_mtime_ns and identity.st_size == current.st_size,
                    "校验期间录音已变化，请重新核对", 409)
            duration = int(job.get("duration_ms") or recording.get("duration_ms") or 0)
            require(duration > 0, "音频时长记录无效，无法恢复", 409)
            start_ms = int(job.get("failed_at_ms") or job.get("processed_ms") or 0)
            require(0 <= start_ms <= duration, "音频断点超出范围", 409)
            # Older clients restarted this stream at seq=1, colliding with
            # durable transcript events. Also recover their sequence watermark.
            saved_seq = self._import_saved_seq(db, mid, value.import_id)
            job.update(state="processing", processed_ms=start_ms, resume_from_ms=start_ms,
                       last_event_seq=max(int(job.get("last_event_seq") or 0), saved_seq),
                       resume_count=int(job.get("resume_count") or 0) + 1,
                       started_at=time.time(), error="", last_error="", lease_until=0, **speech)
            m["capture"] = {"status": "importing", "source": "file", "updated_at": time.time()}
            self._event(db, m, "import.resumed", {"from_ms": start_ms, "resume_count": job["resume_count"]})
            self._save(db, m)
            return m

    def finish_import(self, principal, mid, value):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"agent"})
            replacement = meeting.get("audio_retranscription", {}).get("import_id") == value.import_id
            if replacement:
                self._finish_retranscription(db, meeting, principal, value)
        if replacement:
            self.archive_meeting(mid)
            return self.snapshot(principal, mid)["meeting"]
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            job = m.get("audio_import", {})
            require(job.get("import_id") == value.import_id and job.get("state") == "processing", "导入已结束或不是当前任务", 409)
            if value.state == "completed" and job.get("provider") in {"dashscope", "deepseek"}:
                require(job["processed_ms"] >= job["duration_ms"], "仍有音频片段未确认，不能完成导入", 409)
            job.update(state=value.state, error=value.error, finished_at=time.time())
            attempt = int(job.get("resume_count") or 0)
            if value.state != "completed":
                job["failed_at_ms"] = job["processed_ms"]
                job["last_error"] = value.error
            else:
                job.pop("failed_at_ms", None)
                job.pop("resume_from_ms", None)
                job.pop("last_error", None)
            for recording in m.get("recordings", []):
                if recording["epoch"] == value.import_id and recording["state"] == "copying":
                    path = self.writer_for(m).path(recording["path"])
                    recording.update(state="partial" if path.is_file() and path.stat().st_size > 0 else "missing")
            if value.state == "completed":
                job["processed_ms"] = job["duration_ms"]
            # Keep the meeting open: coordinator and queued research must finish
            # after EOF, and the owner can still add or clarify questions.
            m["capture"] = {"status": value.state, "source": "file", "updated_at": time.time()}
            self._event(db, m, "import." + value.state, {})
            if value.state == "completed":
                enroll_reading(m, "import")
            self._save(db, m)
        transcript = self.transcript(principal, mid)
        suffix = f"-r{attempt}" if attempt else ""
        path = m["directory"] + "/transcript-" + value.import_id + suffix + ".md"
        with self.store.transaction() as db:
            # File publication shares the meeting deletion transaction fence.
            m = self._meeting(db, principal, mid, True)
            job = m.get("audio_import", {})
            if (job.get("import_id") != value.import_id or int(job.get("resume_count") or 0) != attempt
                    or job.get("state") != value.state):
                return m
            try:
                self.writer_for(m).write(path, transcript["content"])
                save_state = "saved"
            except (OSError, LiveError):
                save_state = "save_failed"
            m["audio_import"].update(transcript_path=path, transcript_state=save_state)
            self._save(db, m)
        self.archive_meeting(mid)
        return self.snapshot(principal, mid)["meeting"]

    def transcript_etag(self, principal, mid):
        store_ver = self.store.sync_external_version()
        with self.store.read_transaction() as db:
            m = self._meeting(db, principal, mid)
            require(m["state"] != "expired", "会议转写已按期限清理", 409)
            rec_sig = digest(encode([
                (r.get("id"), r.get("epoch"), r.get("source"), r.get("state"),
                 r.get("started_at"), r.get("duration_ms"))
                for r in m.get("recordings", ())
            ]))[:16]
            return f'"transcript:{mid}:{self.boot_id}:{store_ver}:{m.get("transcript_revision_epoch", 0)}:{rec_sig}"'

    def transcript(self, principal, mid):
        from live.meeting_archive import final_segments, render_transcript
        with self.store.read_transaction() as db:
            m = self._meeting(db, principal, mid)
            require(m["state"] != "expired", "会议转写已按期限清理", 409)
            segments = final_segments(self, db, m, include_disputed=True)
            return {"content": render_transcript(m, segments), "filename": "会议转写-" + mid + ".md", "segment_count": len(segments)}

    def question_evidence(self, principal, mid, qid, read):
        """Verify a stored citation and its current utterance in one read snapshot."""
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            require(meeting["state"] in RESEARCH_MEETING_STATES, "会议原话不可用", 409)
            question = self.store._get(db, "wb_question", qid)
            require(question.get("meeting_id") == mid and question.get("id") == qid,
                    "本场没有这条问题", 404)
            require(type(question.get("version")) is int and question["version"] == read.version
                    and type(question.get("generation")) is int and question["generation"] == read.generation
                    and question.get("state") == read.state and read.state not in {"needs_review", "superseded"}
                    and not question.get("basis_stale")
                    and meeting.get("transcript_revision_epoch", 0) == read.transcript_epoch,
                    "问题或转写已变化，请刷新后核对", 409)
            if read.kind == "meeting_evidence":
                require(read.state in {"completed", "insufficient"}, "本次查证尚无最终依据", 409)
                result = question.get("result", question)
                refs = result.get(read.kind) if isinstance(result, dict) else None
            else:
                refs = question.get(read.kind)
            require(isinstance(refs, list) and read.index < len(refs), "没有这条引用记录", 404)
            ref = refs[read.index]
            require(isinstance(ref, dict) and ref.get("meeting_id", mid) == mid
                    and ref.get("segment_id") == read.segment_id
                    and type(ref.get("revision")) is int and ref["revision"] == read.revision,
                    "引用已变化，不能定位", 409)
            segment = self.store._get(db, "wb_segment", mid + ":" + read.segment_id)
            require(segment.get("meeting_id") == mid and segment.get("segment_id") == read.segment_id
                    and segment.get("type") == "transcript.final" and not segment.get("transcript_disputed")
                    and not segment.get("retracted") and not segment.get("interim")
                    and type(segment.get("revision")) is int and segment["revision"] == read.revision,
                    "原话已变化、已撤回或有争议，不能定位", 409)
            text, quote = segment.get("text"), ref.get("quote")
            require(isinstance(text, str) and text.strip(), "没有可核对的原话", 409)
            if read.kind == "meeting_evidence" or "quote" in ref:
                require(isinstance(quote, str) and quote.strip() and quote in text,
                        "引文与原话不一致，不能定位", 409)
            return {**read.model_dump(), "meeting_id": mid, "question_id": qid,
                    "text": text, "quote": quote}

    def transcript_source(self, principal, mid, sid):
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            require(meeting["state"] in RESEARCH_MEETING_STATES, "会议原话不可用", 409)
            segment = self.store._get(db, "wb_segment", mid + ":" + sid)
            require(segment["type"] == "transcript.final", "这段发言已撤回", 409)
            source = {key: segment.get(key) for key in (
                "segment_id", "text", "revision", "event_seq", "occurred_at", "audio_start_ms", "audio_end_ms",
                "transcript_disputed", "manually_corrected")}
            source["title"] = meeting["title"]
            source["can_correct"] = (principal["role"] == "owner" and meeting["state"] == "ended"
                                     and meeting.get("mode") != "demo")
            start, end = source["audio_start_ms"], source["audio_end_ms"]
            if self._is_typed_utterance(segment):
                source.update(source="manual", received_at=segment.get("received_at"),
                              recording_id=None, audio_unavailable_reason="手动补充的文字没有对应录音。")
            elif isinstance(start, int) and isinstance(end, int) and 0 <= start < end:
                source.update(source=segment.get("source"), capture_epoch=segment.get("capture_epoch"))
                try:
                    source.update(transcript_playback(meeting, segment, self.writer_for(meeting)))
                except (LiveError, OSError):
                    source.update(recording_id=None, audio_unavailable_reason="会议录音目录不可用，请检查存储位置。")
            else:
                source.update(recording_id=None, audio_unavailable_reason="这段原话缺少可定位的录音时间。")
            return source

    def correct_transcript(self, principal, mid, sid, value):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(meeting["state"] == "ended", "会议结束后才能更正原话", 409)
            self._require_interactive(meeting)
            segment = self.store._get(db, "wb_segment", mid + ":" + sid)
            require(segment["type"] == "transcript.final" and segment["revision"] == value.expected_revision,
                    "这段原话已更新，请重新打开", 409, code="source_revision_stale")
            corrected = value.text.strip()
            require(bool(corrected), "原话不能为空", 400)
            if corrected != segment["text"] or segment.get("transcript_disputed"):
                db.execute("PRAGMA secure_delete=ON")
                if meeting.get("audio_retranscription", {}).get("state") == "processing":
                    meeting["audio_retranscription"].update(state="cancelled", error="原话已由用户更正，保留当前版本。")
                    self._clear_retranscription(db, mid)
                self._replace_utterance(db, meeting, segment, principal["id"],
                                        text=corrected, manually_corrected=True)
                self._refresh_transcript_dependents(db, meeting, [segment], reconsider=True)
                self.store.optimize_segment_fts(db, incremental=True)
                self._save(db, meeting)
        self.archive_meeting(mid)
        return self.transcript_source(principal, mid, sid)

    def _replace_utterance(self, db, meeting, previous, actor, **changes):
        segment = dict(previous)
        segment.pop("relisten_alternative", None)
        segment.pop("relisten_attempt", None)
        segment.pop("relisten_support", None)
        if segment.get("asr_state") == "pending_refinement":
            segment.pop("asr_state", None)
        if segment.get("code") == "pending_refinement":
            segment.pop("code", None)
        segment.update(revision=previous["revision"] + 1, transcript_disputed=False)
        segment.update(changes)
        if changes.get("asr_refined"):
            segment["asr_state"] = "refined"
        segment.setdefault("transcript_order", previous.get("event_seq", meeting["seq"] + 1))
        segment["event_seq"] = meeting["seq"] + 1
        self.store._put(db, "wb_segment", meeting["id"] + ":" + segment["id"], segment)
        semantic = segment["type"] == "transcript.final" and not segment["transcript_disputed"]
        self.store._append(db, meeting, uid("repair"), segment["type"], actor,
                           self._utterance_payload(segment), semantic)
        return segment

    _QUESTION_SEG_INDEX_MAXSIZE = 32

    def _affected_questions_for_segments(self, db, mid, revisions, *, tx_clean=False):
        if not revisions:
            return []
        if not tx_clean:
            affected = []
            for question in self._items(db, "wb_question", mid):
                refs = question["source_refs"] + (question.get("result") or {}).get("meeting_evidence", [])
                refs += question.get("transcript_dependencies", [])
                if any(ref["segment_id"] in revisions for ref in refs):
                    affected.append(question)
            return affected
        self.store.sync_external_version()
        with self._question_seg_index_lock:
            q_ver = self._question_seg_version
            cached = self._question_seg_index.get(mid)
            if cached is not None and cached[0] == q_ver:
                self._question_seg_index.move_to_end(mid)
                seg_map = cached[1]
            else:
                seg_map = None
        if seg_map is None:
            seg_map = {}
            affected = []
            for question in self._items(db, "wb_question", mid):
                qid = question["id"]
                refs = question["source_refs"] + (question.get("result") or {}).get("meeting_evidence", [])
                refs += question.get("transcript_dependencies", [])
                matched = False
                for ref in refs:
                    sid = ref["segment_id"]
                    if sid in revisions:
                        matched = True
                    bucket = seg_map.get(sid)
                    if bucket is None:
                        seg_map[sid] = {qid}
                    else:
                        bucket.add(qid)
                if matched:
                    affected.append(question)
            with self._question_seg_index_lock:
                if self._question_seg_version == q_ver:
                    self._question_seg_index[mid] = (q_ver, seg_map)
                    self._question_seg_index.move_to_end(mid)
                    while len(self._question_seg_index) > self._QUESTION_SEG_INDEX_MAXSIZE:
                        self._question_seg_index.popitem(last=False)
            return affected
        matched_qids = set()
        for sid in revisions:
            qids = seg_map.get(sid)
            if qids:
                matched_qids.update(qids)
        if not matched_qids:
            return []
        ordered_qids = sorted(matched_qids)
        affected = []
        for offset in range(0, len(ordered_qids), 200):
            chunk = ordered_qids[offset:offset + 200]
            placeholders = ",".join("?" for _ in chunk)
            for row in db.execute(
                f"SELECT data FROM records WHERE kind='wb_question' AND id IN ({placeholders}) ORDER BY id",
                chunk,
            ):
                affected.append(json.loads(row[0]))
        return affected

    def _refresh_transcript_dependents(self, db, meeting, previous, *, reconsider=False, automatic=False, new_revisions=None, _question_index_clean=False):
        tx_ctx = self.store.tx_cache_context(db)
        tx_clean_at_entry = _question_index_clean or bool(tx_ctx and tx_ctx[0])
        from live.transcript_relisten import invalidate_relisten_support
        previous = invalidate_relisten_support(self, db, meeting, previous)
        mid = meeting["id"]
        revisions = {segment["id"]: segment["revision"] for segment in previous}
        target_revisions = {
            sid: (new_revisions or {}).get(sid, revision + 1)
            for sid, revision in revisions.items()
        }
        meeting["transcript_revision_epoch"] = meeting.get("transcript_revision_epoch", 0) + 1
        meeting["transcript_archive_pending"] = True
        invalidate_reading(meeting)
        self._invalidate_summary(db, meeting)
        self._invalidate_claim_audit(db, meeting)
        if transcript := meeting.get("base_files", {}).get("transcript"):
            transcript["state"] = "stale"
        if meeting.get("audio_import", {}).get("transcript_path"):
            meeting["audio_import"]["transcript_state"] = "stale"
        if replacement := meeting.get("audio_retranscription"):
            replacement["disputed_count"] = db.execute("""SELECT COUNT(*) FROM records
                WHERE kind='wb_segment' AND id>? AND id<?
                AND json_extract(data,'$.transcript_disputed')=1""", (mid + ":", mid + ";")).fetchone()[0]
        if reconsider and not automatic:
            self._carry_completed_publications(db, meeting)
            meeting["generation"] += 1
        epoch = meeting["transcript_revision_epoch"]
        changes = [{"epoch": epoch, "segment_id": sid, "revision": target_revisions[sid]}
                   for sid in revisions]
        meeting["transcript_revision_changes"] = (meeting.get("transcript_revision_changes", []) + changes)[-64:]
        self.invalidate_detection_tasks_batch(db, meeting, target_revisions)
        if ask := getattr(self, "meeting_ask", None):
            ask.purge_segments(db, mid, meeting["project_id"], revisions)
        self.business_memory.invalidate_segments(db, meeting, revisions)
        affected_questions = self._affected_questions_for_segments(
            db, mid, revisions, tx_clean=tx_clean_at_entry,
        )
        previous_by_id = {segment["id"]: segment for segment in previous}
        docs_staled = False
        for question in affected_questions:
            if automatic:
                # Preserve research progress, but only the owner can approve the revised evidence.
                question["feishu_review_required"] = True
                question["source_refs"] = [
                    {**ref, "revision": target_revisions[ref["segment_id"]]} if ref["segment_id"] in target_revisions else ref
                    for ref in question["source_refs"]
                ]
                anchor = question.get("anchor_ref")
                if anchor and anchor.get("segment_id") in target_revisions:
                    question["anchor_ref"] = {**anchor, "revision": target_revisions[anchor["segment_id"]]}
                if question.get("transcript_dependencies"):
                    question["transcript_dependencies"] = [
                        {**ref, "revision": target_revisions[ref["segment_id"]]} if ref["segment_id"] in target_revisions else ref
                        for ref in question["transcript_dependencies"]
                    ]
                should_reconsider = (
                    reconsider
                    and question.get("origin") not in {"manual", "claim_audit"}
                    and question.get("state") in {"insufficient", "completed"}
                    and (question.get("result") or {}).get("evidence_status") == "insufficient"
                    and not question.get("auto_reconsidered_after_asr")
                )
                if should_reconsider:
                    matched_sids = {
                        ref["segment_id"]
                        for ref in question["source_refs"] + (question.get("result") or {}).get("meeting_evidence", []) + question.get("transcript_dependencies", [])
                        if ref.get("segment_id") in revisions
                    }
                    entity_shifted = False
                    for sid in matched_sids:
                        row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (mid + ":" + sid,)).fetchone()
                        if not row:
                            continue
                        new_text = json.loads(row[0]).get("text", "")
                        old_text = previous_by_id.get(sid, {}).get("text", "")
                        if _asr_entity_changed(old_text, new_text, question):
                            entity_shifted = True
                            break
                    if entity_shifted:
                        question.update(
                            state="superseded",
                            generation=question["generation"] + 1,
                            basis_stale=True,
                            auto_reconsidered_after_asr=True,
                            stage="原话专名已自动更正，重新识别查证",
                            updated_at=time.time(),
                        )
                        question.pop("summary_term_correction", None)
                        self._clear_ephemeral_question(question["id"], meeting["id"])
                        question.pop("progress", None)
                        docs_staled = self._mark_document_stale(db, question) or docs_staled
                self.store._put(db, "wb_question", question["id"], question)
                continue
            self._clear_ephemeral_question(question["id"], meeting["id"])
            question.update(state="needs_review", generation=question["generation"] + 1, basis_stale=True,
                            stage="原话已更正，正在重新判断", updated_at=time.time())
            question.pop("summary_term_correction", None)
            if reconsider and question["origin"] not in {"manual", "claim_audit"} and not automatic:
                question.update(state="superseded", stage="原话已更正，重新识别问题")
            question.pop("progress", None)
            docs_staled = self._mark_document_stale(db, question) or docs_staled
            self.store._put(db, "wb_question", question["id"], question)
        if reconsider and not meeting.get("coordinator_error"):
            if meeting["semantic_seq"] > meeting["coordinator_cursor"]:
                meeting.update(coordinator_state="pending", pending_since=time.time())
            elif meeting["coordinator_state"] == "running":
                meeting["coordinator_state"] = "idle"
        return docs_staled

    @staticmethod
    def _auto_summary_enabled(meeting):
        perms = meeting.get("permissions") or {}
        flag = perms.get("auto_summary")
        return bool(perms.get("model")) if flag is None else bool(flag and perms.get("model"))

    def _validate_permissions(self, value):
        require(not value.model or self.capabilities.get("model_enabled"), "请先在设置中配置并启用文字模型", 409)
        require(not value.search or self.capabilities.get("search_enabled"), "请先在设置中配置并启用搜索服务", 409)
        require(not value.search or value.model, "查证需要同时允许文字模型", 400)
        require(not value.auto_search or value.search, "自动检索需要同时允许搜索服务", 400)
        require(not value.auto_summary or value.model, "会后自动纪要需要同时允许文字模型", 400)

    def _bind_model(self, db, meeting, value, require_recipient):
        if not value.model:
            return
        ask = getattr(self, "meeting_ask", None)
        recipient = ask._recipient(db, allow_write=False) if ask else None
        require(recipient and ((not require_recipient and value.model_recipient is None)
                or value.model_recipient == recipient["recipient_id"]),
                "模型接收方已变化，请刷新后重新确认本场授权", 409)
        meeting["permissions"]["model_recipient"] = recipient["recipient_id"]
        if meeting["data_scope"] == "synthetic":
            # This marker is server-only. Old clients preselected both services.
            meeting["permissions"]["example_consent_version"] = 1

    @staticmethod
    def _parse_authorization_generation(record) -> int | None:
        if not isinstance(record, dict):
            return None
        if "authorization_generation" not in record:
            return 0
        raw = record["authorization_generation"]
        if type(raw) is int and raw >= 0:
            return raw
        return None

    def _local_only_allows_external_grant(self, meeting, claimed=None) -> bool:
        if self._is_meeting_local_only_active(meeting):
            return False
        if claimed is not None:
            if not isinstance(claimed, dict) or self._is_meeting_local_only_active(claimed):
                return False
            live_gen = self._parse_authorization_generation(meeting)
            claimed_gen = self._parse_authorization_generation(claimed)
            if live_gen is None or claimed_gen is None or live_gen != claimed_gen:
                return False
        return True

    def meeting_model_allowed(self, db, meeting, claimed=None, *, _recipient_cache=None):
        """Check within the caller's existing transaction. Never mint a grant on read."""
        if not self._local_only_allows_external_grant(meeting, claimed):
            return False
        if not self.capabilities.get("model_enabled") or not has_consent_receipt(meeting):
            return False
        ask = getattr(self, "meeting_ask", None)
        if not ask:
            return False
        if db is None:
            with self.store.read_transaction() as reader:
                return self.meeting_model_allowed(reader, meeting, claimed, _recipient_cache=_recipient_cache)
        if _recipient_cache is not None and "model" in _recipient_cache:
            recipient = _recipient_cache["model"]
        else:
            recipient = ask._recipient(db, allow_write=False)
            if _recipient_cache is not None:
                _recipient_cache["model"] = recipient
        if not recipient or not ask._meeting_allowed(meeting, recipient["recipient_id"]):
            return False
        if claimed is None:
            return True
        # Search-only edits update the general permission timestamp, not the
        # continuous model grant. Legacy bound rows start at their recorded time.
        live = meeting["permissions"]
        original = claimed.get("permissions") or {}
        grant = live.get("model_granted_at", live.get("updated_at"))
        return bool(grant and meeting["id"] == claimed["id"] and claimed.get("data_scope") == meeting["data_scope"]
                    and ask._meeting_allowed(claimed, recipient["recipient_id"])
                    and grant == original.get("model_granted_at", original.get("updated_at")))

    def _bind_search(self, db, meeting, value, require_recipient):
        if not value.search:
            return
        ask = getattr(self, "meeting_ask", None)
        recipient = ask._search_recipient(db) if ask else None
        require(recipient and (value.search_recipient == recipient["recipient_id"]
                or (not require_recipient and value.search_recipient is None)),
                "搜索接收方已变化或未获确认，请刷新后重新确认", 409)
        meeting["permissions"].update(search_recipient=recipient["recipient_id"], search_grant_id=uid("search-grant"))

    def meeting_search_allowed(self, db, meeting, claimed=None, *, _recipient_cache=None):
        if not self._local_only_allows_external_grant(meeting, claimed):
            return False
        if not self.capabilities.get("search_enabled") or not has_consent_receipt(meeting):
            return False
        ask = getattr(self, "meeting_ask", None)
        if not ask:
            return False
        if db is None:
            with self.store.read_transaction() as reader:
                return self.meeting_search_allowed(reader, meeting, claimed, _recipient_cache=_recipient_cache)
        if _recipient_cache is not None and "search" in _recipient_cache:
            recipient = _recipient_cache["search"]
        else:
            recipient = ask._search_recipient(db)
            if _recipient_cache is not None:
                _recipient_cache["search"] = recipient
        current = meeting.get("permissions") or {}
        if not (recipient and current.get("search") and current.get("search_recipient") == recipient["recipient_id"]):
            return False
        if claimed is None:
            return True
        original = claimed.get("permissions") or {}
        return bool(claimed["id"] == meeting["id"] and claimed.get("data_scope") == meeting["data_scope"]
                    and has_consent_receipt(claimed) and original.get("search")
                    and original.get("search_recipient") == current["search_recipient"]
                    and original.get("search_grant_id") == current.get("search_grant_id")
                    and current.get("search_grant_id"))

    def validate_search_request(self, principal, work):
        with self.store.read_transaction() as db:
            q, meeting = self._valid_work(db, principal, work)
            expected = work["question"]
            require(q.get("public_query_origin") in {"owner", "model"} and q.get("public_query")
                    and q["public_query"] == expected.get("public_query")
                    and q["public_query_origin"] == expected.get("public_query_origin"),
                    "检索词或来源已变更，请重新查证", 409)
            require(self.meeting_model_allowed(db, meeting, work["meeting"])
                    and self.meeting_search_allowed(db, meeting, work["meeting"])
                    and not self.blocked_reason(meeting, q, db=db),
                    "搜索接收方或本场授权已变更，请重新确认", 403)

    def permissions(self, principal, mid, value, *, require_recipient=False, audio_digest=None):
        ask = getattr(self, 'meeting_ask', None)
        with (ask.settings.lock if ask else nullcontext()), self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] in RESEARCH_MEETING_STATES, "会议数据已清理，无法查证", 409)
            if audio_digest:
                self._check_audio_import(db, m["project_id"], audio_digest, target=m)
            require(m.get("mode") != "demo" or not (value.model or value.search or value.auto_search or value.auto_summary),
                    "内置演示不启用联网服务，请新建会议使用查证", 409)
            self._validate_permissions(value)
            previous = m.get("permissions") or {}
            valid_previous_format = has_consent_receipt(m)
            dumped = value.model_dump()
            if dumped.get("auto_summary") is None:
                dumped["auto_summary"] = bool(value.model)
            prev_auto_summary = (
                bool(previous.get("model"))
                if previous.get("auto_summary") is None
                else bool(previous.get("auto_summary"))
            )
            m["permissions"] = {**dumped, "updated_at": time.time(), "actor_id": principal["id"]}
            self._bind_model(db, m, value, require_recipient)
            self._bind_search(db, m, value, require_recipient)
            new_search = m["permissions"].get("search_recipient")
            changed_search = bool(previous.get("search_recipient") != new_search or previous.get("search") != value.search
                                  or (new_search and not previous.get("search_grant_id")))
            if new_search and not changed_search and previous.get("search_grant_id"):
                m["permissions"]["search_grant_id"] = previous["search_grant_id"]
            changed = previous.get("model") and (
                not valid_previous_format or not value.model
                or previous.get("model_recipient") != m["permissions"].get("model_recipient"))
            if previous.get("model") and previous.get("updated_at") and not changed:
                if (
                    not changed_search
                    and prev_auto_summary == dumped["auto_summary"]
                    and all(previous.get(key) == flag for key, flag in dumped.items() if key != "auto_summary")
                ):
                    m["permissions"] = previous
                    return m
                m["permissions"]["model_granted_at"] = previous.get("model_granted_at", previous.get("updated_at"))
            if not dumped.get("auto_summary"):
                _revoke_unconsumed_end_grant(m)
            if changed:
                _revoke_unconsumed_end_grant(m)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_page'").fetchone():
                    db.execute("DELETE FROM wb_minutes_page WHERE project=? AND mid=?",(m["project_id"],mid))
                self._stop_pending_summary(db, m)
                self._stop_pending_claim_audit(db, m)
            if changed:
                for task in self._detection_tasks(db, mid):
                    if task["state"] in {"pending", "running"}:
                        task.update(state="needs_review", lease=None, updated_at=time.time())
                        self.store._put(db, "wb_detection_task", task["id"], task)
            for q in self._items(db, "wb_question", mid):
                automatic_query_revoked = not value.auto_search and q.get("public_query_origin") == "model"
                if automatic_query_revoked:
                    q.update(public_query="", public_query_origin="")
                if ((q["state"] == "running" and (not value.model or automatic_query_revoked
                        or ((not value.search or changed_search) and (q.get("web_search_requested")
                             or not (needs_internal_records(q) or is_grounded_explanation(q))))))
                        or (changed and q["state"] in {"running", "queued", "backlog", "candidate", "waiting_dependency"})):
                    self._apply_ephemeral_question(q)
                    self._clear_ephemeral_question(q["id"], mid)
                    q.update(state="paused", generation=q["generation"] + 1,
                             stage="本场联网授权已变更，请确认后重试", updated_at=time.time())
                self.store._put(db, "wb_question", q["id"], q)
            m.update(generation=m["generation"] + 1, coordinator_error=None, coordinator_continuations=0)
            m["coordinator_state"] = "pending" if m["semantic_seq"] > m["coordinator_cursor"] else "idle"
            from live.meeting_archive import runtime_identity
            perm_event = value.model_dump(exclude_none=True)
            if os.environ.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS") != "1":
                perm_event["phase"] = "permissions_updated"
                perm_event["runtime"] = runtime_identity(include_backend=True)
            self._event(db, m, "meeting.permissions", perm_event)
            old_model = (previous.get("model"), previous.get("model_recipient"))
            new_model = (m["permissions"].get("model"), m["permissions"].get("model_recipient"))
            if old_model == new_model and previous.get("updated_at") is not None:
                m["permissions"]["memory_source_version"] = previous.get("memory_source_version", previous["updated_at"])
            self._save(db, m)
            if old_model != new_model:
                self.business_memory.invalidate_source(db, m)
        self._notify_work("learning")
        return m

    @staticmethod
    def _require_interactive(meeting):
        require(meeting.get("mode") != "demo", "内置演示只供回看，请新建会议加入讨论", 409,
                write_status="not_applied")

    def utterance(self, principal, mid, value, *, interactive=False):
        now = time.time()
        event = AudioEvent(meeting_id=mid, capture_epoch="manual", stream_id=principal["id"],
                           seq=1, type="transcript.final", source="microphone", occurred_at=str(now),
                           segment_id=value.segment_id or uid("segment"), revision=value.revision,
                           audio_start_ms=0, audio_end_ms=0, text=value.text)
        ack = self.audio(principal, mid, event, manual=True, event_id=value.event_id, interactive=interactive)
        if "payload" in ack:
            return {**ack, "payload": self._public_utterance(ack["payload"])}
        return ack

    MAX_AUDIO_BATCH_EVENTS = 128

    @staticmethod
    def _compact_audio_batch_result(event: dict, value: AudioEvent) -> dict:
        compact = {k: v for k, v in event.items() if k != "payload"}
        # Even a no-op acknowledgement must identify the queued record.
        compact.setdefault("meeting_id", value.meeting_id)
        compact.setdefault("source_event_id", f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}")
        return compact

    @staticmethod
    def _transcript_meta(value, seg_row, *, needs_cls: bool) -> dict:
        if not seg_row:
            return {
                "canonical_segment_id": f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}",
                "current_revision": int(value.revision),
                "current_type": value.type,
                "audio_start_ms": value.audio_start_ms,
                "audio_end_ms": value.audio_end_ms,
                "needs_acoustic_classification": False,
            }
        return {
            "canonical_segment_id": seg_row["segment_id"],
            "current_revision": int(seg_row["revision"]),
            "current_type": seg_row["type"],
            "acoustic_revision": seg_row.get("acoustic_revision", 0),
            "audio_start_ms": seg_row.get("audio_start_ms"),
            "audio_end_ms": seg_row.get("audio_end_ms"),
            "needs_acoustic_classification": bool(needs_cls),
        }

    def _apply_audio_post_commit_effects(self, mid: str, effects_list: list[dict]):
        if not effects_list:
            return
        refresh_index = False
        archive_meeting = False
        notify_scopes = set()
        notify_all = False
        for eff in effects_list:
            if update := eff.get("level_update"):
                self._set_ephemeral_level(mid, **update)
            if eff.get("refresh_index"):
                refresh_index = True
            if eff.get("archive_meeting"):
                archive_meeting = True
            if eff.get("notify_work") is not None:
                notify_all |= not eff["notify_work"]
                notify_scopes.update(eff["notify_work"])
        if refresh_index:
            self.publish_index(mid)
        if archive_meeting:
            self.archive_meeting(mid)
        if notify_all or notify_scopes:
            self._notify_work(*(() if notify_all else sorted(notify_scopes)))

    def _finish_audio_write(self, db, m, effects_list, home_sig_before, pending_interims, *, level_order):
        if not effects_list:
            return
        # Only the last operation in the committed prefix is observable. Stamp
        # it before releasing the writer, including when a later item failed.
        for eff in reversed(effects_list):
            if op := eff.get("ephemeral_level"):
                eff["level_update"] = dict(
                    updated_at=time.time(), level=op[1], order=level_order,
                    version=self.store.write_version, accepts=self._capture_accepts_level(m),
                )
                break
        pure_finals = home_sig_before is not None and all(e.get("pure_live_final") for e in effects_list)
        if any(e["meeting_dirty"] for e in effects_list):
            clear_level = any(e["ephemeral_level"] == ("clear", None) for e in effects_list)
            self._save(db, m, flush_ephemeral_level=not (clear_level or pure_finals))
        self._interim_write_local.active = all(e["is_pure_interim"] for e in effects_list)
        if pure_finals:
            self._tx_delta_local.scope = "transcript_final_only"
            self._interim_write_local.home_unchanged = self._home_meeting_sig(m) == home_sig_before
        if pending_interims:
            mid = m["id"]
            self.store.notify_after_commit(db, lambda: self._publish_audio_interims(mid, pending_interims))

    def _publish_audio_interims(self, mid, pending):
        updates = {}
        for sid, segment in pending.items():
            if segment is None:
                self._clear_ephemeral_interim(mid, sid)
            else:
                updates[sid] = segment
        if not updates:
            return
        # The writer is released before callbacks run. A later final, end or
        # deletion must win even when publication of this batch is delayed.
        for _ in range(3):
            with self.store.read_transaction() as reader:
                version = self.store.write_version
                active = reader.execute(
                    "SELECT 1 FROM records WHERE kind='wb_meeting' AND id=? AND json_extract(data,'$.state')='active'",
                    (mid,),
                ).fetchone()
                if not active:
                    return
                keys = [mid + ":" + sid for sid in updates]
                persisted = {row[0] for row in reader.execute(
                    f"SELECT id FROM wb_segment_meta WHERE id IN ({','.join('?' for _ in keys)})", keys,
                )}
            with self._ephemeral_lock:
                if version != self.store.write_version:
                    continue
                for sid, segment in updates.items():
                    if mid + ":" + sid in persisted:
                        continue
                    live = self._ephemeral_interims.setdefault(mid, {})
                    if sid not in live or live[sid]["revision"] < segment["revision"]:
                        live[sid] = segment
                        self._interim_seq[mid] = self._interim_seq.get(mid, 0) + 1
                        self._bump_ephemeral(mid)
                return

    def _audio_item_in_tx(self, db, principal, mid, value, *, m, pending_interims, manual=False, event_id=""):
        require(value.meeting_id == mid, "音频会议 ID 不匹配", 400)
        data = value.model_dump(exclude_none=True)
        effects = {
            "is_pure_interim": False,
            "refresh_index": False,
            "archive_meeting": False,
            "notify_work": None,
            "ephemeral_level": None,
            "meeting_dirty": False,
        }
        # A batch sees its own accepted interims. Publish them only after commit.
        def _prior_interim(sid):
            if sid in pending_interims:
                return pending_interims[sid]
            with self._ephemeral_lock:
                prior = (self._ephemeral_interims.get(mid) or {}).get(sid)
                if prior is None and m["state"] == "ended":
                    tail = self._ended_interim_tails.get(mid)
                    if tail is not None and tail[0] >= time.time():
                        prior = tail[1].get(sid)
                return prior

        if not manual:
            if value.source == "file" and m.get("audio_retranscription", {}).get("import_id") == value.capture_epoch:
                if value.type == "audio.level":
                    re_job = m["audio_retranscription"]
                    require(re_job["state"] == "processing" and value.provider in {None, "apple_local"},
                            "不是当前本机重转写任务", 409)
                    return {"type": value.type, "accepted": True}, effects
                return self._stage_retranscription(db, m, value, data), effects
        if value.type == "audio.level" and not manual:
            source_lvl = f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}"
            previous_lvl = db.execute("SELECT data FROM events WHERE meeting=? AND source=?", (mid, source_lvl)).fetchone()
            if previous_lvl:
                prior = json.loads(previous_lvl[0])
                require(prior["payload"] == data, "相同事件 ID 携带不同内容", 409)
                return prior, effects
            needs_durable_write = False
            was_observed = bool(((m.get("capture_epochs") or {}).get(value.capture_epoch) or {}).get("observed_audio"))
            epoch_lvl = self._capture_event_binding(m, value) if value.source != "file" else None
            if value.source == "file":
                job = m.get("audio_import", {})
                require(m.get("input_kind") == "audio_file" and job.get("import_id") == value.capture_epoch
                        and job.get("state") == "processing", "不是当前音频导入任务", 409)
                if value.stream_id == "file-" + value.capture_epoch and value.seq > int(job.get("last_event_seq") or 0):
                    needs_durable_write = True
            else:
                require(m.get("input_kind", "live") == "live", "音频导入会议不接收实时采音", 409)
                if epoch_lvl is not None and (value.frames_received or value.audio_end_ms) and not was_observed:
                    needs_durable_write = True
            require(m["state"] == "active", "会议已经结束" if m["state"] == "ended" else "会议数据已到期，不再接收内容", 409)
            if not needs_durable_write:
                lvl = value.level if value.level is not None else min(value.rms or 0, 1)
                effects["ephemeral_level"] = ("set", lvl)
                return {"type": value.type, "accepted": True}, effects
        if value.provider == "qwen_local" and value.text and value.type.startswith("transcript."):
            from live.transcript_refiner import collect_speech_hotwords, normalize_qwen_transcript

            def _lazy_prior_refs():
                sid_lookup = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
                mem_prev = _prior_interim(sid_lookup)
                if mem_prev:
                    return (mem_prev.get("raw_asr_text") or "", mem_prev.get("text") or "")
                prior_row = db.execute(
                    "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                    (mid + ":" + sid_lookup,),
                ).fetchone()
                if not prior_row:
                    return ()
                prior_seg = json.loads(prior_row[0])
                return (prior_seg.get("raw_asr_text") or "", prior_seg.get("text") or "")

            normalized = normalize_qwen_transcript(
                value.text,
                reference_texts=_lazy_prior_refs,
                hotwords=lambda: collect_speech_hotwords(self, db, m),
            )
            if normalized != value.text:
                value = value.model_copy(update={"text": normalized})
                data = value.model_dump(exclude_none=True)
        source = f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}"
        if manual:
            source = "manual:" + (event_id or f"{principal['id']}:{value.segment_id}:{value.revision}")
            # The receive clock is not part of a manual event's identity.
            data.pop("occurred_at", None)

        previous = db.execute("SELECT data FROM events WHERE meeting=? AND source=?", (mid, source)).fetchone()
        if previous:
            prior = json.loads(previous[0])
            original = prior["payload"]
            if "source_revision" in prior:
                original = {**original, "revision": prior["source_revision"]}
            require(original == data, "相同事件 ID 携带不同内容", 409)
            if value.type.startswith("transcript."):
                sid_p = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
                cur_row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (mid + ":" + sid_p,)).fetchone()
                cur_seg = json.loads(cur_row[0]) if cur_row else None
                needs_cls = bool(
                    cur_seg and not manual and value.type == "transcript.final"
                    and value.source in {"microphone", "system"} and m["state"] == "active"
                    and cur_seg.get("revision") == prior.get("current_revision", value.revision)
                    and (speakers := getattr(self, "speaker_local", None))
                    and speakers.needs_replay_in(db, m, cur_seg)
                )
                prior = {**prior, **self._transcript_meta(value, cur_seg, needs_cls=needs_cls)}
            return prior, effects
        was_observed = bool(((m.get("capture_epochs") or {}).get(value.capture_epoch) or {}).get("observed_audio"))
        epoch = self._capture_event_binding(m, value) if not manual and value.source != "file" else None
        if epoch is not None and epoch.get("observed_audio") and not was_observed:
            effects["meeting_dirty"] = True
        if value.source == "file":
            job = m.get("audio_import", {})
            require(m.get("input_kind") == "audio_file" and job.get("import_id") == value.capture_epoch
                    and job.get("state") == "processing", "不是当前音频导入任务", 409)
            if value.stream_id == "file-" + value.capture_epoch:
                if value.seq > int(job.get("last_event_seq") or 0):
                    job["last_event_seq"] = value.seq
                    effects["meeting_dirty"] = True
            if value.type.startswith("transcript."):
                require(value.audio_end_ms <= job["duration_ms"], "转写时间超出音频范围", 400)
        elif not manual:
            require(m.get("input_kind", "live") == "live", "音频导入会议不接收实时采音", 409)
        is_transcript = value.type.startswith("transcript.")
        require(m["state"] in {"active", "ended"}, "会议数据已到期，不再接收内容", 409)
        if m["state"] == "ended":
            require((is_transcript and value.type != "transcript.interim"
                     and time.time() - m["ended_at"] <= LIVE_TRANSCRIPT_TAIL_SECONDS)
                    or (value.type == "audio.recording"
                        and time.time() - m["ended_at"] <= LIVE_RECORDING_TAIL_SECONDS),
                    "会议已经结束", 409)
        refresh_index = False
        interim_ack = None
        previous_segment = None
        segment = None
        same_audio = False
        is_acoustic_refinement = False
        is_fallback_unrefined = False
        sid = None
        if is_transcript:
            sid = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
            key = mid + ":" + sid
            row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (key,)).fetchone()
            previous_segment = json.loads(row[0]) if row else None
            if previous_segment is None or previous_segment["type"] == "transcript.interim":
                mem_prev = _prior_interim(sid)
                if mem_prev and (previous_segment is None or mem_prev["revision"] > previous_segment["revision"]):
                    previous_segment = mem_prev
            if previous_segment is None and value.code == "fallback_unrefined":
                return {"type": value.type, "accepted": True, **self._transcript_meta(value, None, needs_cls=False)}, effects
            require(m["state"] != "ended" or previous_segment is not None, "结束后只接受已有片段的尾部修订", 409)
            effective_revision = value.revision
            if previous_segment:
                if previous_segment.get("source_event_id") == source and value.type == "transcript.interim" and not manual:
                    require(previous_segment.get("interim_payload") == data, "相同事件 ID 携带不同内容", 409)
                    return {"id": f"{mid}:interim:{sid}:{previous_segment['revision']}",
                            "seq": previous_segment["event_seq"], "meeting_id": mid,
                            "source_event_id": source, "type": value.type,
                            "actor_ref": principal["id"],
                            "received_at": previous_segment["received_at"], "payload": data,
                            **self._transcript_meta(value, previous_segment, needs_cls=False)}, effects
                if previous_segment.get("manually_corrected"):
                    if previous_segment.get("asr_state") == "pending_refinement" or previous_segment.get("code") == "pending_refinement":
                        cleaned = dict(previous_segment)
                        cleaned.pop("asr_state", None)
                        if cleaned.get("code") == "pending_refinement":
                            cleaned.pop("code", None)
                        self.store._put(db, "wb_segment", key, cleaned)
                        effects["meeting_dirty"] = True
                        previous_segment = cleaned
                    return {"type": value.type, "accepted": True, **self._transcript_meta(value, previous_segment, needs_cls=False)}, effects
                if (previous_segment["type"] == "transcript.retracted"
                        and value.supersedes_revision is not None
                        and value.supersedes_revision < previous_segment["revision"]):
                    return {"type": value.type, "accepted": True, **self._transcript_meta(value, previous_segment, needs_cls=False)}, effects
                if value.supersedes_revision is not None and value.revision <= previous_segment["revision"]:
                    if value.code == "fallback_unrefined":
                        if previous_segment.get("asr_state") == "pending_refinement" or previous_segment.get("code") == "pending_refinement":
                            cleaned = dict(previous_segment)
                            cleaned["asr_state"] = "fallback_unrefined"
                            cleaned["code"] = "fallback_unrefined"
                            self.store._put(db, "wb_segment", key, cleaned)
                            effects["meeting_dirty"] = True
                            previous_segment = cleaned
                        return {"type": value.type, "accepted": True, **self._transcript_meta(value, previous_segment, needs_cls=False)}, effects
                    if value.provider == "qwen_local" or value.code == "refined":
                        if previous_segment["type"] == "transcript.final" and not previous_segment.get("manually_corrected"):
                            effective_revision = previous_segment["revision"] + 1
                            data["revision"] = effective_revision
                        else:
                            return {"type": value.type, "accepted": True, **self._transcript_meta(value, previous_segment, needs_cls=False)}, effects
                require(effective_revision > previous_segment["revision"], "片段修订过期", 409)
            now = time.time()
            event_seq = (previous_segment["event_seq"] if previous_segment and value.type == "transcript.interim"
                         else m["seq"] + 1)
            first_received_at = (
                min(previous_segment.get("first_received_at", previous_segment.get("received_at", now)),
                    previous_segment.get("received_at", now))
                if previous_segment and previous_segment["type"] != "transcript.interim"
                else now
            )
            segment = {**data, "id": sid, "segment_id": sid, "meeting_id": mid,
                       "event_seq": event_seq, "received_at": now, "first_received_at": first_received_at}
            is_acoustic_refinement = (
                value.type == "transcript.final"
                and (value.provider == "qwen_local" or value.code == "refined")
            )
            is_fallback_unrefined = (
                value.type == "transcript.final" and value.code == "fallback_unrefined"
            )
            if value.type == "transcript.final":
                same_audio = (
                    previous_segment is not None and previous_segment.get("type") == "transcript.final"
                    and all(previous_segment.get(k) == segment.get(k)
                            for k in ("capture_epoch", "source", "audio_start_ms", "audio_end_ms"))
                )
                segment["acoustic_revision"] = (
                    previous_segment.get("acoustic_revision", 0)
                    if same_audio else effective_revision
                )
                if value.code == "pending_refinement":
                    segment["asr_state"] = "pending_refinement"
                elif is_acoustic_refinement:
                    segment["asr_state"] = "refined"
                    segment["asr_refined"] = True
                    if previous_segment and previous_segment.get("type") == "transcript.final":
                        segment["raw_asr_text"] = previous_segment.get("raw_asr_text", previous_segment.get("text", ""))
                elif is_fallback_unrefined:
                    segment["asr_state"] = "fallback_unrefined"
            if value.type == "transcript.interim" and not manual:
                segment["source_event_id"] = source
                segment["interim_payload"] = data
            if previous_segment and previous_segment["type"] != "transcript.interim":
                segment["transcript_order"] = previous_segment.get("transcript_order", previous_segment["event_seq"])
            if value.type == "transcript.interim" and not manual and not row:
                effects["interims"] = {sid: segment}
            else:
                self.store._put(db, "wb_segment", key, segment)
                if previous_segment and previous_segment["type"] == "transcript.interim":
                    effects["interims"] = {sid: None}
                if (not row and previous_segment and value.type == "transcript.final"
                        and getattr(self.store, "_minutes_restore_fence", None) is not None):
                    db.execute("UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1")
            if (previous_segment and previous_segment.get("type") == "transcript.final"
                    and (value.type != "transcript.final" or not same_audio)
                    and (speakers := getattr(self, "speaker_local", None))):
                speakers.reconcile_changed_audio_in(db, m, segment_id=sid, segment=segment)
            if value.type == "transcript.interim" and not manual:
                interim_ack = {
                    "id": f"{mid}:interim:{sid}:{effective_revision}", "seq": event_seq,
                    "meeting_id": mid, "source_event_id": source, "type": value.type,
                    "actor_ref": principal["id"], "received_at": now, "payload": data,
                    **self._transcript_meta(value, segment, needs_cls=False),
                }
                if not previous_segment or previous_segment.get("type") == "transcript.interim":
                    effects["is_pure_interim"] = True
                    return interim_ack, effects
                # A higher revision can reopen a finalized segment. It must
                # invalidate its prior evidence without persisting interim events.
            was_final_retraction = (
                value.type in {"transcript.retracted", "transcript.interim"}
                and previous_segment is not None
                and previous_segment.get("type") == "transcript.final"
            )
            if (
                (value.type == "transcript.final" or was_final_retraction)
                and not (m["state"] == "ended" and m.get("research_paused"))
                and not m.get("coordinator_error")
                and m["coordinator_state"] not in {"failed", "outcome_unknown", "running", "retry_wait"}
            ):
                if m["coordinator_state"] != "pending":
                    m["pending_since"] = now
                m["coordinator_state"] = "pending"
        elif value.type.startswith("asr."):
            self._apply_speech_event(m, value, epoch)
        else:
            if value.type == "audio.recording":
                self._recording_event(m, value)
                if value.source != "file" and (speakers := getattr(self, "speaker_local", None)):
                    speakers.recording_closed(db, m, value.capture_epoch, value.source)
                if value.source == "file":
                    m["audio_import"]["original_state"] = value.state
            if value.type == "import.progress":
                require(value.source == "file" and value.audio_end_ms is not None, "导入进度无效", 400)
                job = m["audio_import"]
                require(job["processed_ms"] <= value.audio_end_ms <= job["duration_ms"], "导入进度超出范围", 400)
                job["processed_ms"] = value.audio_end_ms
                effects["meeting_dirty"] = True
                return {"type": value.type, "accepted": True}, effects
            if value.type == "audio.level":
                m["capture"].update(updated_at=time.time(), level=value.level if value.level is not None else min(value.rms or 0, 1))
                effects["ephemeral_level"] = ("clear", None)
                effects["meeting_dirty"] = True
                return {"type": value.type, "accepted": True}, effects
            if value.type == "audio.gap" and epoch is not None:
                control = value.stream_id == "control-" + value.capture_epoch
                gap_sources = list(epoch.get("sources") or ()) if control else [value.source]
                for src in gap_sources:
                    if value.code == "route_interrupted":
                        require(not control and value.audio_end_ms <= 1000 * (time.time() - epoch["started_at"] + 30),
                                "设备中断时间超出本场收听范围", 409)
                    gap = {"source": src, "start_ms": value.audio_start_ms,
                           "end_ms": value.audio_end_ms, "code": value.code}
                    if gap not in epoch["gaps"]:
                        epoch["gaps"].append(gap)
                    tx_src = m.setdefault("transcription", {}).setdefault(src, {})
                    if tx_src.get("capture_epoch") != value.capture_epoch:
                        tx_src.clear()
                        tx_src.update(capture_epoch=value.capture_epoch, gaps=[])
                    tx_gaps = tx_src.setdefault("gaps", [])
                    if gap not in tx_gaps:
                        tx_gaps.append(gap)
                    tx_src["updated_at"] = time.time()
            local_gap = (value.type == "audio.gap" and epoch is not None
                         and value.code == "route_interrupted" and not control)
            if not local_gap and value.type not in {"audio.recording", "audio.model_status", "model.status"}:
                prev_capture = m.get("capture") or {}
                prev_interrupted = prev_capture.get("interrupted_code")
                prev_interrupted_epoch = prev_capture.get("interrupted_epoch")
                normalized_status = value.state or value.status or value.type.removeprefix("audio.")
                if value.type == "audio.gap" and value.code:
                    next_interrupted = value.code
                    next_interrupted_epoch = value.capture_epoch
                elif value.type == "audio.ready" or (
                        value.type == "audio.status"
                        and normalized_status in {"running", "listening", "recording"}):
                    next_interrupted = None
                    next_interrupted_epoch = None
                else:
                    next_interrupted = prev_interrupted
                    next_interrupted_epoch = prev_interrupted_epoch
                effects["ephemeral_level"] = ("clear", None)
                m["capture"] = {"status": normalized_status, "updated_at": time.time(),
                                "source": value.source,
                                "level": value.level if value.level is not None else min(value.rms or 0, 1),
                                "code": value.code}
                if next_interrupted:
                    m["capture"]["interrupted_code"] = next_interrupted
                    if next_interrupted_epoch:
                        m["capture"]["interrupted_epoch"] = next_interrupted_epoch
            if value.type == "audio.status" and value.state == "stopped":
                for recording in m.get("recordings", []):
                    if recording["epoch"] == value.capture_epoch and recording["state"] == "recording":
                        path = self.writer_for(m).path(recording["path"])
                        recording.update(state="partial" if path.is_file() and path.stat().st_size > 0 else "missing")
        if interim_ack is not None:
            event = interim_ack
        else:
            m["seq"] += 1
            event = {
                "id": m["id"] + ":" + str(m["seq"]),
                "seq": m["seq"],
                "meeting_id": m["id"],
                "source_event_id": source,
                "type": value.type,
                "actor_ref": principal["id"],
                "received_at": time.time(),
                "payload": data,
            }
            if is_transcript and value.type != "transcript.interim":
                m["semantic_seq"] = m["seq"]
            if is_transcript:
                s_ms = segment.get("audio_start_ms")
                e_ms = segment.get("audio_end_ms")
                needs_cls = bool(
                    not manual
                    and value.source != "file"
                    and m["state"] == "active"
                    and segment.get("type") == "transcript.final"
                    and isinstance(s_ms, int)
                    and isinstance(e_ms, int)
                    and 0 <= s_ms < e_ms
                    and not same_audio
                    and (speakers := getattr(self, "speaker_local", None))
                    and speakers.needs_replay_in(db, m, segment)
                )
                if effective_revision != value.revision:
                    event["source_revision"] = value.revision
                event.update(self._transcript_meta(value, segment, needs_cls=needs_cls))
                event_json = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            else:
                event_json = encode(event)
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (m["id"], m["seq"], source, event_json))
        if (value.type == "transcript.final" and
                (previous_segment is None or previous_segment["type"] == "transcript.interim")):
            effects["pure_live_final"] = value.source != "file" and m["state"] == "active"
            invalidate_reading(m)
            if m["state"] == "ended":
                # The tail can turn a provisional utterance into new evidence.
                # File coalescing must not delay invalidating delivered results.
                self._invalidate_summary(db, m)
                self._invalidate_claim_audit(db, m)
        if value.type == "audio.recording" and m["state"] == "ended":
            invalidate_reading(m, source_changed=False)
        effects["meeting_dirty"] = True
        if is_transcript and previous_segment and previous_segment["type"] != "transcript.interim":
            new_revs = {sid: segment["revision"]}
            is_pass2_upgrade = (
                (is_acoustic_refinement or is_fallback_unrefined)
                and (previous_segment.get("asr_state") == "pending_refinement" or value.supersedes_revision is not None)
            )
            if is_pass2_upgrade:
                from live.transcript_refiner import is_substantive_refinement
                old_cursor = m.get("coordinator_cursor", 0)
                already_scanned = previous_segment["event_seq"] <= old_cursor
                substantive = is_substantive_refinement(previous_segment.get("text", ""), value.text or "")
                staled = self._refresh_transcript_dependents(
                    db, m, [previous_segment],
                    reconsider=(already_scanned and substantive),
                    automatic=True,
                    new_revisions=new_revs,
                    _question_index_clean=True,
                )
                refresh_index = bool(staled)
                if already_scanned and not substantive:
                    other_unread = db.execute(
                        """SELECT 1 FROM wb_segment_meta
                           WHERE meeting_id=? AND type='transcript.final'
                             AND transcript_disputed=0 AND event_seq>? AND id!=?
                           LIMIT 1""",
                        (mid, old_cursor, mid + ":" + sid),
                    ).fetchone() is not None
                    if not other_unread:
                        m["coordinator_cursor"] = m["semantic_seq"]
                        if m.get("coordinator_state") == "pending":
                            m["coordinator_state"] = "idle"
            else:
                staled = self._refresh_transcript_dependents(
                    db, m, [previous_segment], new_revisions=new_revs, _question_index_clean=True,
                )
                refresh_index = bool(staled) or value.type != "transcript.retracted"
            effects["meeting_dirty"] = True
        stopped = value.type == "audio.status" and value.state == "stopped"
        revised = is_transcript and value.type != "transcript.interim"
        if ((stopped and self.background_archives and m.get("input_kind", "live") == "live")
                or (revised and self._reading_is_eligible(m))):
            self._defer_transcript_archive(m)
            effects["meeting_dirty"] = True
        elif stopped or (revised and m["state"] == "ended"):
            effects["archive_meeting"] = True
        effects["refresh_index"] = bool(refresh_index or value.type == "audio.recording")
        if is_transcript:
            effects["notify_work"] = ()
        elif stopped:
            effects["notify_work"] = ("audio",)
        elif value.type == "audio.recording" and m["state"] == "ended":
            effects["notify_work"] = ("audio", "reading") if m.get("transcript_reading") else ("audio",)
        return event, effects

    def audio(self, principal, mid, value, manual=False, event_id="", *, interactive=False):
        require(value.meeting_id == mid, "音频会议 ID 不匹配", 400)
        level_order = next(self._level_order)
        data = value.model_dump(exclude_none=True)

        if value.type == "audio.level" and not manual:
            needs_durable_write = False
            updated_at = time.time()
            with self.store.read_transaction() as db:
                version = self.store.write_version
                m = self._meeting(db, principal, mid, True)
                self.store._acl(db, principal, m["project_id"], {"agent"})
                if value.source == "file" and m.get("audio_retranscription", {}).get("import_id") == value.capture_epoch:
                    re_job = m["audio_retranscription"]
                    require(re_job["state"] == "processing" and value.provider in {None, "apple_local"},
                            "不是当前本机重转写任务", 409)
                    return {"type": value.type, "accepted": True}
                source = f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}"
                previous = db.execute("SELECT data FROM events WHERE meeting=? AND source=?", (mid, source)).fetchone()
                if previous:
                    prior = json.loads(previous[0])
                    require(prior["payload"] == data, "相同事件 ID 携带不同内容", 409)
                    return prior
                epoch = self._capture_event_binding(m, value) if value.source != "file" else None
                if value.source == "file":
                    job = m.get("audio_import", {})
                    require(m.get("input_kind") == "audio_file" and job.get("import_id") == value.capture_epoch
                            and job.get("state") == "processing", "不是当前音频导入任务", 409)
                    if value.stream_id == "file-" + value.capture_epoch and value.seq > int(job.get("last_event_seq") or 0):
                        needs_durable_write = True
                else:
                    require(m.get("input_kind", "live") == "live", "音频导入会议不接收实时采音", 409)
                    if epoch is not None and (value.frames_received or value.audio_end_ms):
                        raw_epoch = (self.store._get(db, "wb_meeting", mid).get("capture_epochs") or {}).get(value.capture_epoch)
                        if raw_epoch is not None and not raw_epoch.get("observed_audio"):
                            needs_durable_write = True
                require(m["state"] == "active", "会议已经结束" if m["state"] == "ended" else "会议数据已到期，不再接收内容", 409)
            if not needs_durable_write:
                lvl = value.level if value.level is not None else min(value.rms or 0, 1)
                self._set_ephemeral_level(mid, updated_at, lvl, order=level_order, version=version,
                                          accepts=self._capture_accepts_level(m))
                return {"type": value.type, "accepted": True}

        if value.type == "transcript.interim" and not manual:
            sid = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
            key = mid + ":" + sid
            source = f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}"
            for _attempt in range(3):
                needs_durable_fallback = False
                need_observed_audio_write = False
                db_segment = None
                meeting_seq = 0
                with self.store.read_transaction() as db:
                    wv_read = self.store.write_version
                    m = self._meeting(db, principal, mid, True)
                    self.store._acl(db, principal, m["project_id"], {"agent"})
                    if value.source == "file" and m.get("audio_retranscription", {}).get("import_id") == value.capture_epoch:
                        needs_durable_fallback = True
                    else:
                        if value.provider == "qwen_local" and value.text:
                            from live.transcript_refiner import collect_speech_hotwords, normalize_qwen_transcript

                            def _lazy_prior_refs_ro():
                                with self._ephemeral_lock:
                                    mem_prev = (self._ephemeral_interims.get(mid) or {}).get(sid)
                                if mem_prev:
                                    return (mem_prev.get("raw_asr_text") or "", mem_prev.get("text") or "")
                                prior_row = db.execute(
                                    "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                                    (key,),
                                ).fetchone()
                                if not prior_row:
                                    return ()
                                prior_seg = json.loads(prior_row[0])
                                return (prior_seg.get("raw_asr_text") or "", prior_seg.get("text") or "")

                            normalized = normalize_qwen_transcript(
                                value.text,
                                reference_texts=_lazy_prior_refs_ro,
                                hotwords=lambda: collect_speech_hotwords(self, db, m),
                            )
                            if normalized != value.text:
                                value = value.model_copy(update={"text": normalized})
                                data = value.model_dump(exclude_none=True)

                        previous = db.execute("SELECT data FROM events WHERE meeting=? AND source=?", (mid, source)).fetchone()
                        if previous:
                            prior = json.loads(previous[0])
                            require(prior["payload"] == data, "相同事件 ID 携带不同内容", 409)
                            cur_row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (key,)).fetchone()
                            cur_seg = json.loads(cur_row[0]) if cur_row else None
                            return {**prior, **self._transcript_meta(value, cur_seg, needs_cls=False)}

                        raw_ep_before = (
                            (m.get("capture_epochs") or {}).get(value.capture_epoch)
                            if value.source != "file" else None
                        )
                        was_observed = bool(raw_ep_before.get("observed_audio")) if raw_ep_before is not None else True
                        epoch = self._capture_event_binding(m, value) if value.source != "file" else None
                        if value.source == "file":
                            job = m.get("audio_import", {})
                            require(m.get("input_kind") == "audio_file" and job.get("import_id") == value.capture_epoch
                                    and job.get("state") == "processing", "不是当前音频导入任务", 409)
                            require(value.audio_end_ms <= job["duration_ms"], "转写时间超出音频范围", 400)
                            if value.stream_id == "file-" + value.capture_epoch and value.seq > int(job.get("last_event_seq") or 0):
                                needs_durable_fallback = True
                        else:
                            require(m.get("input_kind", "live") == "live", "音频导入会议不接收实时采音", 409)
                            if epoch is not None and not was_observed:
                                need_observed_audio_write = True

                        require(m["state"] in {"active", "ended"}, "会议数据已到期，不再接收内容", 409)
                        require(m["state"] == "active", "会议已经结束", 409)
                        if not needs_durable_fallback:
                            row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (key,)).fetchone()
                            db_segment = json.loads(row[0]) if row else None
                            if db_segment is not None and db_segment.get("type") != "transcript.interim":
                                needs_durable_fallback = True
                            elif value.code == "fallback_unrefined" and db_segment is None:
                                with self._ephemeral_lock:
                                    has_mem = sid in (self._ephemeral_interims.get(mid) or {})
                                if not has_mem:
                                    return {"type": value.type, "accepted": True, **self._transcript_meta(value, None, needs_cls=False)}
                            meeting_seq = m["seq"]

                if needs_durable_fallback:
                    break

                if need_observed_audio_write:
                    with self.store.transaction() as db:
                        m_obs = self._meeting(db, principal, mid, True)
                        require(m_obs["state"] == "active", "会议已经结束", 409)
                        ep_obs = (m_obs.get("capture_epochs") or {}).get(value.capture_epoch)
                        if ep_obs is not None and not ep_obs.get("observed_audio"):
                            ep_obs["observed_audio"] = True
                            self._save(db, m_obs)
                        meeting_seq = m_obs["seq"]
                    wv_read = self.store.write_version

                with self._ephemeral_lock:
                    if self.store.write_version != wv_read:
                        continue
                    mem_map = self._ephemeral_interims.get(mid)
                    mem_seg = mem_map.get(sid) if mem_map else None
                    if mem_seg is not None and db_segment is not None:
                        previous_segment = mem_seg if mem_seg["revision"] >= db_segment["revision"] else db_segment
                    else:
                        previous_segment = mem_seg if mem_seg is not None else db_segment

                    if previous_segment is not None:
                        if previous_segment.get("source_event_id") == source:
                            require(previous_segment.get("interim_payload") == data, "相同事件 ID 携带不同内容", 409)
                            return {
                                "id": f"{mid}:interim:{sid}:{previous_segment['revision']}",
                                "seq": previous_segment["event_seq"], "meeting_id": mid,
                                "source_event_id": source, "type": value.type,
                                "actor_ref": principal["id"],
                                "received_at": previous_segment["received_at"], "payload": data,
                                **self._transcript_meta(value, previous_segment, needs_cls=False),
                            }
                        require(value.revision > previous_segment["revision"], "片段修订过期", 409)

                    now = time.time()
                    event_seq = previous_segment["event_seq"] if previous_segment is not None else meeting_seq + 1
                    segment = {
                        **data,
                        "id": sid,
                        "segment_id": sid,
                        "meeting_id": mid,
                        "event_seq": event_seq,
                        "received_at": now,
                        "first_received_at": now,
                        "source_event_id": source,
                        "interim_payload": data,
                    }
                    self._ephemeral_interims.setdefault(mid, {})[sid] = segment
                    self._interim_seq[mid] = self._interim_seq.get(mid, 0) + 1
                    self._bump_ephemeral(mid)
                    return {
                        "id": f"{mid}:interim:{sid}:{value.revision}",
                        "seq": event_seq,
                        "meeting_id": mid,
                        "source_event_id": source,
                        "type": value.type,
                        "actor_ref": principal["id"],
                        "received_at": now,
                        "payload": data,
                        **self._transcript_meta(value, segment, needs_cls=False),
                    }

        with self._interim_aware_transaction() as db:
            m = self._meeting(db, principal, mid, True)
            if interactive:
                self._require_interactive(m)
            if not manual:
                self.store._acl(db, principal, m["project_id"], {"agent"})
            home_sig_before = self._home_meeting_sig(m) if value.type == "transcript.final" else None
            event, eff = self._audio_item_in_tx(
                db, principal, mid, value, m=m, pending_interims={}, manual=manual, event_id=event_id,
            )
            self._finish_audio_write(db, m, [eff], home_sig_before, eff.get("interims", {}), level_order=level_order)
        self._apply_audio_post_commit_effects(mid, [eff])
        return event

    def audio_batch(self, principal, mid, raw_body):
        require(isinstance(raw_body, dict), "请求必须是 JSON 对象", 400)
        require(set(raw_body.keys()) == {"events"}, "批量音频事件请求只接受 events 字段", 400)
        raw_events = raw_body["events"]
        require(isinstance(raw_events, list) and len(raw_events) >= 1, "批量音频事件不能为空", 400)
        require(len(raw_events) <= self.MAX_AUDIO_BATCH_EVENTS,
                f"单次批量音频事件不能超过 {self.MAX_AUDIO_BATCH_EVENTS} 条", 400)

        results = []
        committed_effects = []
        pending_interims = {}
        failed_index = None
        error_status = None
        error_body = None
        last_seq = None

        # A later fast single sample can finish while this batch is still in the writer.
        level_order = next(self._level_order)
        with self._interim_aware_transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            home_sig_before = None
            for idx, raw_item in enumerate(raw_events):
                sp = f"audio_batch_{idx}"
                db.execute(f"SAVEPOINT {sp}")
                m_before = copy.deepcopy(m)
                try:
                    if not isinstance(raw_item, dict):
                        raise LiveError("请求必须是 JSON 对象", 400)
                    item_value = AudioEvent.model_validate(raw_item)
                    if idx == 0 and item_value.type == "transcript.final":
                        home_sig_before = self._home_meeting_sig(m)
                    res, eff = self._audio_item_in_tx(
                        db, principal, mid, item_value, m=m, pending_interims=pending_interims,
                    )
                    db.execute(f"RELEASE SAVEPOINT {sp}")
                except LiveError as exc:
                    db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    db.execute(f"RELEASE SAVEPOINT {sp}")
                    m = m_before
                    failed_index = idx
                    error_status = exc.status
                    error_body = {"error": str(exc), **exc.details}
                    break
                except ValidationError:
                    db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    db.execute(f"RELEASE SAVEPOINT {sp}")
                    m = m_before
                    failed_index = idx
                    error_status = 400
                    error_body = {"error": "字段或动作不符合实时契约"}
                    break
                compact = self._compact_audio_batch_result(res, item_value)
                results.append(compact)
                if isinstance(compact.get("seq"), int):
                    last_seq = compact["seq"]
                committed_effects.append(eff)
                pending_interims.update(eff.get("interims", {}))
            self._finish_audio_write(db, m, committed_effects, home_sig_before, pending_interims, level_order=level_order)

        if committed_effects:
            self._apply_audio_post_commit_effects(mid, committed_effects)

        response = {
            "accepted_count": len(results),
            "failed_index": failed_index,
            "error_status": error_status,
            "error_body": error_body,
            "results": results,
            "last_result": results[-1] if results else None,
            "last_seq": last_seq,
        }
        if failed_index == 0 and not results:
            return {**(error_body or {"error": "批量音频事件处理失败"}), **response}, int(error_status or 400)
        return response, 200

    def _refs(self, db, m, refs):
        for ref in refs:
            s = self.store._get(db, "wb_segment", m["id"] + ":" + ref["segment_id"])
            require(s["revision"] == ref["revision"] and s["type"] == "transcript.final"
                    and not s.get("transcript_disputed"), "依据发言已被更正或撤回", 409,
                    code='source_revision_stale')

    def _discussion_context(self, db, meeting, question, *, segments=None):
        """Pin relevant final utterances to this run without sending the whole meeting."""
        if segments is None:
            segments = self._ordered_final_utterances(db, meeting)
        basis_ids = {r["segment_id"] for r in question["source_refs"]}
        positions = [i for i, s in enumerate(segments) if s["id"] in basis_ids]
        if not positions:
            return []
        basis_limit = min(5000, 14000 // len(positions))
        neighbours = set(range(max(0, positions[0] - 2), positions[0]))
        neighbours.update(range(positions[-1] + 1, min(len(segments), positions[-1] + 2)))
        context = []
        for i in sorted(set(positions) | neighbours):
            segment = segments[i]
            is_basis = segment["id"] in basis_ids
            limit = basis_limit if is_basis else 1000
            context.append({"segment_id": segment["id"], "revision": segment["revision"],
                            "text": segment["text"][:limit], "is_basis": is_basis, "event_seq": segment["event_seq"],
                            "transcript_order": segment.get("transcript_order", segment["event_seq"]),
                            "truncated": len(segment["text"]) > limit})
        return context

    def _final_utterances(self, db, meeting):
        return sorted((s for s in self._items(db, "wb_segment", meeting["id"])
                       if s["type"] == "transcript.final" and not s.get("transcript_disputed")),
                      key=lambda s: s["event_seq"])

    def _ordered_final_utterances(self, db, meeting):
        return sorted((s for s in self._items(db, "wb_segment", meeting["id"])
                       if s["type"] == "transcript.final" and not s.get("transcript_disputed")),
                      key=lambda s: (s.get("transcript_order", s["event_seq"]), s["event_seq"]))

    def _claim_window_segments(self, db, m, refs):
        """Load bounded [-4, +1] non-disputed final neighborhoods for `refs` in canonical order."""
        if not refs:
            return []
        from live.feishu_sync import _segment_sort_key, _window_segments_for_ref
        mid = m["id"]
        by_id = {}
        seen_sids = set()
        for ref in refs:
            sid = ref["segment_id"]
            if sid in seen_sids:
                continue
            seen_sids.add(sid)
            target = self.store._get(db, "wb_segment", mid + ":" + sid)
            for seg in _window_segments_for_ref(db, mid, target, include_disputed=False):
                by_id[seg["id"]] = seg
        return sorted(by_id.values(), key=lambda seg: (*_segment_sort_key(seg), seg["id"]))

    def _related_utterances(self, question, segments, context):
        terms = relevance_terms(question['title'] + ' ' + (question.get('grounding_quote') or ''))
        used = {s['segment_id'] for s in context}
        matches = []
        for s in segments:
            if s['id'] in used:
                continue
            rank = len(terms & relevance_terms(s['text']))
            if rank:
                matches.append((rank, s['event_seq'], s))
        return [{'segment_id': s['id'], 'revision': s['revision'], 'event_seq': s['event_seq'],
                 'transcript_order': s.get('transcript_order', s['event_seq']),
                 'text': s['text'][:1000], 'truncated': len(s['text']) > 1000}
                for _, _, s in sorted(matches, key=lambda row: row[:2], reverse=True)[:5]]

    def _new_question(self, db, m, title, refs, origin="manual", public_query="", candidate=False,
                      original_target=None, anchor_ref=None, evidence_need=None, grounding=None, web_search_requested=False,
                      defer_research=False):
        require(m["state"] == "active" or (origin in {"coordinator", "claim_audit"} and m["state"] == "ended"), "会议已结束", 409)
        self._refs(db, m, refs)
        title = title.strip()
        require(bool(title), "问题不能为空", 400)
        query = public_query.strip()
        require(not web_search_requested or query, "请填写允许发往搜索服务的公开检索词", 400)
        scope = target_key(target_for({"title": title, "public_query": query, "original_target": original_target}))
        if origin != "claim_audit":
            for q in self._items(db, "wb_question", m["id"]):
                # Only ignore sentence-ending question marks for automatic proposals with the same nonempty query.
                if q["title"] != title and not (origin == "coordinator" and query and q["public_query"] == query
                        and q["title"].rstrip("?？") == title.rstrip("?？")):
                    continue
                if origin == "coordinator" and scope != target_key(target_for(q)):
                    continue
                if web_search_requested and not (q.get("web_search_requested") and q["public_query"] == query):
                    continue  # A prior model answer does not satisfy an explicit request for sources.
                if (origin == "coordinator" and q["state"] in {"cancelled", "paused", "outcome_unknown"}
                        and q["public_query"] == query):
                    return q  # New model output cannot override a user's stop or retry decision.
                if (q["state"] not in {"cancelled", "superseded"}
                        and (origin != "coordinator" or q["public_query"] == query)):
                    return q
        waiting = sum(q["state"] == "queued" for q in self._items(db, "wb_question", m["id"]))
        needs_approval = candidate and not m.get("permissions", {}).get("auto_search")
        state = "candidate" if needs_approval else ("backlog" if waiting >= 20 else "queued")
        q = {"id": uid("question"), "meeting_id": m["id"], "project_id": m["project_id"], "title": title,
             "original_title": title, "detection_context": "meeting", "version": 1, "generation": 1, "state": state, "stage": "等待研究",
             "origin": origin, "manual_requested": origin in {"manual", "claim_audit"}, "request_kind": "inferred" if candidate else "explicit",
             "defer_research": defer_research,
             "source_refs": refs, "public_query": public_query.strip(),
             "public_query_origin": "model" if public_query.strip() and origin == "coordinator" else "owner" if public_query.strip() else "", "priority": 0,
             "created_at": time.time(), "updated_at": time.time(), "basis_stale": False,
             "history": [], "result": None, "artifact_id": None}
        if web_search_requested:
            q["web_search_requested"] = True
        if original_target:
            q["original_target"] = original_target
        if evidence_need:
            q["evidence_need"] = evidence_need
        if grounding:
            q.update(grounding)
        # Scheduling may promote a repeated inference to explicit, but that is not a new request.
        q["initial_request_kind"] = "inferred" if candidate else "explicit"
        wait_for_public_query(m, q)
        if refs:
            q["anchor_ref"] = anchor_ref or refs[0]
        self.store._put(db, "wb_question", q["id"], q)
        self._event(db, m, "question.created", {"question_id": q["id"], "state": state, "source_refs": refs})
        return q

    def question(self, principal, mid, value, *, interactive=False):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            if interactive:
                self._require_interactive(m)
            q = self._new_question(db, m, value.title, [r.model_dump() for r in value.source_refs],
                                   public_query=value.public_query, web_search_requested=value.web_search_requested)
            self._save(db, m)
        self._notify_work()
        return q

    def _question_basis_valid(self, db, m, q):
        if q.get("basis_stale"):
            return False
        for ref in q.get("source_refs") or ():
            sid = ref.get("segment_id")
            rev = ref.get("revision")
            if not sid or type(rev) is not int:
                return False
            row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (m["id"] + ":" + sid,)).fetchone()
            if not row:
                return False
            seg = json.loads(row[0])
            if seg.get("type") != "transcript.final" or seg.get("transcript_disputed") or seg.get("revision") != rev:
                return False
        return True

    def edit(self, principal, qid, value, *, interactive=False):
        with self.store.transaction() as db:
            q = self.store._get(db, "wb_question", qid)
            m = self._meeting(db, principal, q["meeting_id"], True)
            if interactive:
                self._require_interactive(m)
            actor = self.store._acl(db, principal, m["project_id"], {"owner", "member", "agent"})
            require(m["state"] in RESEARCH_MEETING_STATES, "会议数据已清理，无法查证", 409, write_status="not_applied")
            require(q["version"] == value.expected_version, "问题已有新版本，请刷新", 409, write_status="not_applied")
            new_title = value.title.strip()
            require(bool(new_title), "问题不能为空", 400, write_status="not_applied")
            query = value.public_query.strip()
            require(not value.web_search_requested or query, "请填写允许发往搜索服务的公开检索词", 400, write_status="not_applied")
            # Rebuild surviving final refs before checking term-correction eligibility.
            refs = []
            for ref in q["source_refs"]:
                s = self.store._get(db, "wb_segment", m["id"] + ":" + ref["segment_id"])
                if s["type"] == "transcript.final":
                    refs.append({"segment_id": s["id"], "revision": s["revision"]})
            origin_title = (q.get("original_title") or "").strip()
            if value.apply_terms_to_summary:
                require(actor["role"] == "owner", "仅工作区主持人可确认将修正术语用于本场纪要", 403, write_status="not_applied")
                require(not has_local_material(q), "包含本地参考资料的问题不可将术语更正用于本场纪要", 400, write_status="not_applied")
                current_segments = final_segments(self, db, m)
                current_by_id = {s["id"]: s for s in current_segments}
                require(_summary_refs_current(refs, current_by_id),
                        "仅关联本场有效原话的问题可将修正术语用于本场纪要", 400, write_status="not_applied")
                require(bool(origin_title) and new_title != origin_title,
                        "请先修改问题标题中的术语或型号，再确认用于本场纪要", 400, write_status="not_applied")
                require(_bounded_term_diff_pair(origin_title, new_title, limit=120) is not None,
                        "标题修改部分无法识别为有效术语差异", 400, write_status="not_applied")
                active_terms = self._summary_term_corrections(db, m, current_segments)
                other_active = [item for item in active_terms if item["question_id"] != qid]
                require(len(other_active) < MAX_SUMMARY_TERM_CORRECTIONS,
                        f"每场会议最多确认 {MAX_SUMMARY_TERM_CORRECTIONS} 条本场纪要术语更正，请先取消其他问题上的确认后再试",
                        409, write_status="not_applied")
            was_deferred = bool(q.get("defer_research"))
            stored_meeting_evidence = (q.get("result") or {}).get("meeting_evidence")
            q["history"].append({"version": q["version"], "title": q["title"], "state": q["state"], "result": q["result"]})
            q.update(title=new_title, version=q["version"] + 1, generation=q["generation"] + 1,
                     state="queued", stage="范围已更新，等待研究", result=None, error=None, error_details=None,
                     manual_requested=True, priority=0,
                     updated_at=time.time())
            q.pop("progress", None)
            if not q.get("detection_context"):
                # The user has supplied the new title/query; this cannot certify
                # historical material or turn the prior result into public evidence.
                q["detection_context"] = "reviewed_legacy"
            q.pop("original_target", None)
            q.pop("web_search_requested", None)
            q.pop("evidence_need", None)
            q.pop("grounding_quote", None)
            q.pop("external_fact", None)
            q.pop("auto_query_pending", None)
            if query:
                q["public_query"] = query
                q["public_query_origin"] = "owner"
                if value.web_search_requested:
                    q["web_search_requested"] = True
            else:
                q["public_query"] = ""
                q["public_query_origin"] = ""
            # Update basis to the latest surviving final; retracted evidence needs manual confirmation.
            q.update(source_refs=refs, basis_stale=False)
            if q.get("anchor_ref"):
                q["anchor_ref"] = next((ref for ref in refs if ref["segment_id"] == q["anchor_ref"]["segment_id"]), refs[0] if refs else None)
            if not query and m.get("mode") != "demo" and not needs_internal_records(q):
                if m.get("permissions", {}).get("auto_search"):
                    q["auto_query_pending"] = True
                else:
                    q.update(state="needs_query", stage="请补充允许公开发送的检索词，再开始查证")
            if q["state"] in {"queued", "backlog"}:
                q["defer_research"] = False
                if was_deferred:
                    q["feishu_review_required"] = True
            if value.apply_terms_to_summary:
                q["summary_term_correction"] = {
                    "enabled": True,
                    "from_title": origin_title,
                    "confirmed_title": new_title,
                    "version": q["version"],
                    "confirmed_at": time.time(),
                }
            else:
                q.pop("summary_term_correction", None)
            db.execute("PRAGMA secure_delete=ON")
            db.execute("DELETE FROM records WHERE kind='wb_question_source_text' AND id=?", (qid,))
            self._clear_ephemeral_question(qid, m["id"])
            self._mark_document_stale(db, q)
            self.store._put(db, "wb_question", qid, q)
            self._event(db, m, "question.revised", {
                "question_id": qid,
                "version": q["version"],
                "apply_terms_to_summary": bool(q.get("summary_term_correction")),
            })
            self._save(db, m)
            refreshed_learning = bool(m["state"] == "ended" and stored_meeting_evidence)
            if refreshed_learning:
                self.business_memory.refresh_learning_sources(db, m)
        self.publish_index(m["id"])
        self._notify_work("learning") if refreshed_learning else self._notify_work()
        return self._redact_question_for_role(q, actor["role"])

    def action(self, principal, qid, value, *, interactive=False):
        with self.store.transaction() as db:
            q = self.store._get(db, "wb_question", qid)
            m = self._meeting(db, principal, q["meeting_id"], True)
            if interactive:
                self._require_interactive(m)
            actor = self.store._acl(db, principal, m["project_id"], {"owner", "member", "agent"})
            require(q["version"] == value.expected_version, "问题已有新版本，请刷新", 409, write_status="not_applied")
            require(m["state"] in RESEARCH_MEETING_STATES, "会议数据已清理，无法查证", 409, write_status="not_applied")
            was_completed = q["state"] == "completed"
            was_inactive = q["state"] in {"cancelled", "superseded"}
            term_correction_cleared = False
            if value.web_search_requested:
                require(value.action == "approve" and value.public_query.strip(), "请确认允许外发的检索词后再联网查证", 400, write_status="not_applied")
            if value.action == "prioritize":
                require(q["state"] in UNSTARTED, "只有尚未开始的问题可以优先查证", 409, write_status="not_applied")
                require(self._question_basis_valid(db, m, q), "先修改问题并确认更正后的依据", 409, write_status="not_applied")
                was_deferred = bool(q.get("defer_research"))
                q["priority"] = max(1, int(q.get("priority") or 0))
                if was_deferred and self._can_reexecute_question(m, q):
                    q["defer_research"] = False
                    q["feishu_review_required"] = True
            elif value.action == "cancel":
                q.update(state="cancelled", stage="已取消", generation=q["generation"] + 1)
                q.pop("auto_query_pending", None)
                if q.pop("summary_term_correction", None):
                    term_correction_cleared = True
            else:
                require(self._question_basis_valid(db, m, q), "先修改问题并确认更正后的依据", 409, write_status="not_applied")
                require(q["state"] != "running", "问题正在执行", 409, write_status="not_applied")
                was_deferred = bool(q.get("defer_research"))
                if was_inactive and q.pop("summary_term_correction", None):
                    # Legacy cancelled/superseded records never silently resurrect term confirmations on retry.
                    term_correction_cleared = True
                q.update(state="queued", stage="等待研究", generation=q["generation"] + 1, error=None, error_details=None,
                         manual_requested=True)
                q.pop("resume_queued", None)
                q.pop("progress", None)
                q.pop("started_at", None)
                if value.public_query.strip():
                    q["public_query"] = value.public_query.strip()
                    q["public_query_origin"] = "owner"
                    q["web_search_requested"] = value.web_search_requested
                    q.pop("auto_query_pending", None)
                if self._can_reexecute_question(m, q):
                    q["defer_research"] = False
                    if was_deferred:
                        q["feishu_review_required"] = True
            if value.action != "prioritize":
                self._clear_ephemeral_question(qid, m["id"])
            q["updated_at"] = time.time()
            self.store._put(db, "wb_question", qid, q)
            event_payload = {"question_id": qid}
            if term_correction_cleared:
                event_payload["summary_term_correction_cleared"] = True
            self._event(db, m, "question." + value.action, event_payload)
            self._save(db, m)
            refreshed_learning = bool(
                m["state"] == "ended" and was_completed and q["state"] != "completed"
                and (q.get("result") or {}).get("meeting_evidence")
            )
            if refreshed_learning:
                self.business_memory.refresh_learning_sources(db, m)
        self._notify_work("learning") if refreshed_learning else self._notify_work()
        return self._redact_question_for_role(q, actor["role"])

    def control(self, principal, mid, action, *, capture_epoch=None):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            actor = self.store._acl(db, principal, m["project_id"], {"owner", "member", "agent"})
            require(action in {"pause_research", "resume_research", "retry_coordinator", "end"}, "未知会议操作", 400)
            require(m["state"] in RESEARCH_MEETING_STATES, "会议数据已清理，无法查证", 409)
            if capture_epoch is not None:
                recordings = m.get("recordings") or []
                require(action == "end" and recordings and recordings[-1]["epoch"] == capture_epoch
                        and capture_epoch in m.get("capture_epochs", {}), "本场收听已变化", 409)
                if m["state"] == "ended":
                    return self._redact_meeting_for_role(m, actor["role"])
            if action == "end":
                require(m["state"] == "active", "会议已结束，可继续已有问题的查证", 409)
                require(all(capture_released(epoch) for epoch in m.get('capture_epochs', {}).values()),
                        "录音仍在收尾或保存失败，请确认已保存再结束会议", 409)
                require(m.get("audio_import", {}).get("state") != "processing", "请先等待导入保存完成", 409)
            if action == "retry_coordinator":
                require(m["coordinator_state"] != "running", "问题识别正在执行，请等待本次结果", 409)
                require(m["coordinator_state"] in {"failed", "outcome_unknown"} or m.get("coordinator_error") or m.get('detection_service_error'),
                        "问题识别没有失败，无需重试", 409)
                require(not m["research_paused"], "请先恢复自动查证，再重试问题识别", 409)
                m.update(coordinator_continuations=0, coordinator_error=None,
                         coordinator_error_details=None, coordinator_error_message=None,
                         coordinator_state="pending" if m["semantic_seq"] > m["coordinator_cursor"] else "idle")
                m.pop("coordinator_retry", None)
                self.clear_detection_service_error(m)
            elif action == "end":
                m["research_paused"] = True
                # Completed answers remain publishable after capture stops.
                # Carry only their existing publication fence across this transition;
                # permission changes, edits and cancellation still invalidate it.
                self._carry_completed_publications(db, m)
                m["generation"] += 1
                m["coordinator_state"] = "idle"
                m.pop("coordinator_retry", None)
                ended_at = time.time()
                m.update(state="ended", ended_at=ended_at, capture={"status": "stopped"})
                self.store.notify_after_commit(db, lambda: self._retire_ephemeral_interims_on_end(mid, ended_at))
                restricted = self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m)
                cancelled_in_end = False
                if restricted:
                    summary = m.get("summary") or {}
                    if (summary.get("state") in {"pending", "running"}
                            and not (summary.get("draft_grant") and self._grant_current(db, m))):
                        self._stop_pending_summary(db, m, defer_file=True)
                        cancelled_in_end = True
                    if (m.get("claim_audit") or {}).get("state") in {"pending", "running"}:
                        self._stop_pending_claim_audit(db, m)
                        cancelled_in_end = True
                    if hasattr(self, "business_memory"):
                        self.business_memory._cancel(db, m["project_id"], mid)
                        self.business_memory._cancel_fact_job(db, m["project_id"], mid)
                enroll_reading(m, "live")
                deferred = bool(self.background_archives) and m.get("input_kind", "live") == "live"
                if deferred:
                    self._defer_transcript_archive(m)
                else:
                    m["transcript_archive_pending"] = True
                    m["transcript_archive_reading_refresh"] = False
                # Freeze the maximum authority for all three End paths in the
                # same commit. Publication rechecks current permissions and
                # recipient under lock.
                if "post_minutes" in m:
                    from live.minutes_scope import automatic_grant
                    post_ready = bool(automatic_grant(self, db, m))
                    post_waiting = (
                        not post_ready and m["post_minutes"].get("enabled")
                        and not m.get("display_shared")
                        and (m.get("local_only") or {}).get("state") == "stopping_external"
                    )
                    grant_val = _grant_version(m) if (post_ready or post_waiting) else None
                else:
                    grant_val = (
                        _grant_version(m)
                        if (not restricted and self._auto_summary_enabled(m) and self._summary_allowed(db, m))
                        else None
                    )
                _write_end_grant(m, grant_val)
                self._schedule_merged_audio_if_needed(m)
            else:
                paused = action == "pause_research"
                if m["research_paused"] == paused:
                    return self._redact_meeting_for_role(m, actor["role"])
                # Scheduling controls do not invalidate paid work already in
                # flight, its publication fence, or its committed input cursor.
                m["research_paused"] = paused
                if not paused and m["coordinator_state"] == "idle" and not m.get("coordinator_error"):
                    m["coordinator_state"] = "pending" if m["semantic_seq"] > m["coordinator_cursor"] else "idle"
            for q in self._items(db, "wb_question", mid):
                if action == "end" and q["state"] in ACTIVE | {"backlog"}:
                    self._apply_ephemeral_question(q, consume=True)
                    self._clear_ephemeral_question(q["id"], mid)
                    q.update(resume_queued=True, state="paused", stage="会议已结束，查证已暂停，可继续查证",
                             generation=q["generation"] + 1, updated_at=time.time())
                    if q.get("progress"):
                        q["progress"].update(finished_at=time.time(), updated_at=time.time())
                    self.store._put(db, "wb_question", q["id"], q)
                elif (action == "resume_research" and q["state"] == "paused" and not q["basis_stale"]
                      and (m["state"] == "ended" or q.get("resume_queued", False))):
                    # An explicit post-meeting resume includes jobs interrupted
                    # by End in older versions. Failed/unknown outcomes remain
                    # separate and still need their own explicit retry.
                    self._clear_ephemeral_question(q["id"], mid)
                    q.update(state="backlog", stage="等待研究", updated_at=time.time())
                    if m["state"] == "ended":
                        q["manual_requested"] = False
                    q.pop("resume_queued", None)
                    q.pop("progress", None)
                    q.pop("started_at", None)
                    self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "meeting." + action, {})
            self._save(db, m)
            if action == "end":
                committed_resp = (
                    self._prepare_meeting_for_snapshot(db, m, actor)
                    if cancelled_in_end
                    else self._redact_meeting_for_role(m, actor["role"])
                )
        if action == "end":
            if not deferred:
                try:
                    archived = self.archive_meeting(mid)
                except InterruptedError:
                    raise
                except (sqlite3.OperationalError, OSError, LiveError, StageBusy):
                    archived = None
                if archived is not None:
                    with self.store.read_transaction() as db:
                        fresh = self._meeting(db, principal, mid)
                        actor = self.store._acl(db, principal, fresh["project_id"], {"owner", "member", "agent"})
                        committed_resp = (
                            self._prepare_meeting_for_snapshot(db, fresh, actor)
                            if cancelled_in_end
                            else self._redact_meeting_for_role(fresh, actor["role"])
                        )
            self._notify_work("audio", "reading", "learning")
            return committed_resp
        if action in {"resume_research", "retry_coordinator"}:
            self._notify_work()
        return self._redact_meeting_for_role(m, actor["role"])

    @staticmethod
    def _diag_attempt_fields(version, generation):
        if os.environ.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS") == "1":
            return {}
        return {"version": version, "generation": generation}

    @staticmethod
    def _can_reexecute_question(meeting, question):
        runnable_state = question["state"] in {"queued", "backlog"} or (
            question["state"] == "candidate" and bool(meeting.get("permissions", {}).get("auto_search"))
        )
        if not runnable_state:
            return False
        return not (
            meeting.get("mode") != "demo"
            and question.get("evidence_need") in {"public", "mixed"}
            and not question.get("auto_query_pending")
            and (not question.get("public_query") or (
                question.get("public_query_origin") == "model"
                and restrict_public_query(question["public_query"])))
        )

    @classmethod
    def _candidate_ready(cls, meeting, question):
        return (question["state"] == "candidate" and question["origin"] == "coordinator"
                and not question["basis_stale"] and meeting["state"] in RESEARCH_MEETING_STATES
                and (not meeting["research_paused"] or int(question.get("priority") or 0) > 0)
                and cls._can_reexecute_question(meeting, question))

    @staticmethod
    def _automation_held(meeting, question):
        manual = question.get("manual_requested", question.get("origin") == "manual")
        prioritized = int(question.get("priority") or 0) > 0
        pending = question["state"] in {"queued", "backlog"} or (
            question["state"] == "candidate" and meeting.get("permissions", {}).get("auto_search"))
        return bool(meeting["research_paused"] and pending and not manual and not prioritized)

    def _mark_document_stale(self, db, q):
        if q.get("artifact_id"):
            doc = self.store._get(db, "wb_document", q["artifact_id"])
            if not doc.get("basis_stale"):
                doc.update(basis_stale=True)
                if doc["state"] == "pending":
                    doc["state"] = "superseded"
                self.store._put(db, "wb_document", doc["id"], doc)
                return True
        return False

    def _load_schedule_v2(self, db, project_id):
        default = {"boot_id": self.boot_id, "realtime_p1_streak": 0, "bg_p1_streak": 0, "realtime_auto_streak": 0}
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (SCHEDULE_V2_KIND, project_id)).fetchone()
        if not row:
            return default, False
        try:
            parsed = json.loads(row[0])
        except (ValueError, TypeError):
            return default, True
        if (not isinstance(parsed, dict)
                or parsed.get("boot_id") != self.boot_id
                or any(type(parsed.get(k)) is not int or not (0 <= parsed[k] <= 3) for k in SCHEDULE_V2_STREAKS)):
            return default, True
        return {"boot_id": self.boot_id, **{k: parsed[k] for k in SCHEDULE_V2_STREAKS}}, False

    @staticmethod
    def _lane_auto_order(lane_qs, p1_streak, now):
        p1 = sorted((q for q in lane_qs if research_priority(q) == 1), key=lambda q: (q["created_at"], q["id"]))
        p2_aged = sorted((q for q in lane_qs if research_priority(q) == 2 and now - q["created_at"] >= 120),
                         key=lambda q: (q["created_at"], q["id"]))
        p2_fresh = sorted((q for q in lane_qs if research_priority(q) == 2 and now - q["created_at"] < 120),
                          key=lambda q: (q["created_at"], q["id"]))
        if p1_streak >= 3 and p2_aged:
            return p2_aged + p1 + p2_fresh
        return p1 + p2_aged + p2_fresh

    @classmethod
    def _order_claim_candidates(cls, qs, meetings, schedule_v2, now):
        p0 = sorted((q for q in qs if research_priority(q) == 0),
                    key=lambda q: (-int(q.get("priority") or 0), q["created_at"], q["id"]))
        rt_auto = [q for q in qs if research_priority(q) != 0 and coordinator_lane(meetings[q["meeting_id"]]) == "realtime"]
        bg_auto = [q for q in qs if research_priority(q) != 0 and coordinator_lane(meetings[q["meeting_id"]]) == "background"]
        rt_ordered = cls._lane_auto_order(rt_auto, schedule_v2["realtime_p1_streak"], now)
        bg_ordered = cls._lane_auto_order(bg_auto, schedule_v2["bg_p1_streak"], now)
        if schedule_v2["realtime_auto_streak"] >= 3:
            bg_aged = sorted((q for q in bg_auto if now - q["created_at"] >= 120),
                             key=lambda q: (q["created_at"], q["id"]))
            if bg_aged:
                bg_aged_ids = {q["id"] for q in bg_aged}
                bg_rest = [q for q in bg_ordered if q["id"] not in bg_aged_ids]
                return p0 + bg_aged + rt_ordered + bg_rest
        return p0 + rt_ordered + bg_ordered

    def _has_realtime_open(self, db, *, _recipient_cache=None):
        for (raw,) in db.execute(
            """SELECT data FROM records INDEXED BY idx_wb_m_active_del
               WHERE kind='wb_meeting'
                 AND json_extract(data,'$.state') IN ('active','deleting')
                 AND json_extract(data,'$.state')='active'
                 AND COALESCE(json_extract(data,'$.research_paused'),0)=0"""
        ):
            m = json.loads(raw)
            if (coordinator_lane(m) == "realtime" and not m.get("research_paused")
                    and not self.blocked_reason(m, db=db, _recipient_cache=_recipient_cache)):
                return True
        return False

    def claim(self, principal):
        pid = principal["project_id"]
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            active_rows = db.execute(
                "SELECT data FROM records WHERE kind='wb_question' AND json_extract(data,'$.state') IN ('running','queued','backlog','candidate')"
            ).fetchall()
            if not active_rows:
                return None
            active_questions = [json.loads(r[0]) for r in active_rows]
            meetings = self._fetch_meetings_by_ids(db, (q["meeting_id"] for q in active_questions))
            active_questions = [q for q in active_questions if q["meeting_id"] in meetings
                                and meetings[q["meeting_id"]]["state"] not in DELETION_FENCED_STATES]
            running = [q for q in active_questions if q["state"] == "running"]
            candidates = [q for q in active_questions if q["project_id"] == pid]
            if not candidates:
                return None
            schedule_v2, needs_write = self._load_schedule_v2(db, pid)
            if not needs_write:
                for q in candidates:
                    m = meetings[q["meeting_id"]]
                    if q['state'] in {'queued', 'backlog', 'candidate'}:
                        prev_state = q['state']
                        wait_for_public_query(m, q)
                        if q['state'] == 'needs_query' and prev_state != 'needs_query':
                            needs_write = True
                            break
                    if self._candidate_ready(m, q):
                        needs_write = True
                        break
            if not needs_write:
                eligible = [q for q in candidates if meetings[q["meeting_id"]]["state"] in RESEARCH_MEETING_STATES
                            and not self._automation_held(meetings[q["meeting_id"]], q)]
                queued_count = sum(q["state"] == "queued" for q in eligible)
                if queued_count < 20 and any(q["state"] == "backlog" for q in eligible):
                    needs_write = True
                elif len(running) < 2:
                    qs = self._order_claim_candidates(
                        [q for q in eligible if q["state"] in {"queued", "backlog"}],
                        meetings,
                        schedule_v2,
                        time.time(),
                    )
                    if qs:
                        rcache = {}
                        background_running = sum(coordinator_lane(meetings[q["meeting_id"]]) == "background" for q in running)
                        realtime_open = None
                        for q in qs:
                            m = meetings[q["meeting_id"]]
                            prio = research_priority(q)
                            lane = coordinator_lane(m)
                            if lane == "background" and background_running >= 1 and prio != 0:
                                if realtime_open is None:
                                    realtime_open = self._has_realtime_open(db, _recipient_cache=rcache)
                                if realtime_open:
                                    continue
                            reason = self.blocked_reason(m, q, db=db, _recipient_cache=rcache)
                            if reason:
                                if (m.get("mode") != "demo" and not q.get("public_query")
                                        and reason in {"未生成公开检索词，请补充后查证", "请先确认可公开发送的检索词"}):
                                    needs_write = True
                                    break
                                if q.get("stage") != reason:
                                    needs_write = True
                                    break
                                continue
                            needs_write = True
                            break
            if not needs_write:
                return None
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            schedule_v2, reset_schedule = self._load_schedule_v2(db, pid)
            if reset_schedule:
                self.store._put(db, SCHEDULE_V2_KIND, pid, schedule_v2)
            active_questions = [
                json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM records WHERE kind='wb_question' AND json_extract(data,'$.state') IN ('running','queued','backlog','candidate')"
                )
            ]
            meetings = self._fetch_meetings_by_ids(db, (q["meeting_id"] for q in active_questions))
            active_questions = [q for q in active_questions if q["meeting_id"] in meetings
                                and meetings[q["meeting_id"]]["state"] not in DELETION_FENCED_STATES]
            running = [q for q in active_questions if q["state"] == "running"]
            candidates = [q for q in active_questions if q["project_id"] == pid]
            if not candidates:
                return None
            for q in candidates:
                m = meetings[q["meeting_id"]]
                if q['state'] in {'queued', 'backlog', 'candidate'}:
                    wait_for_public_query(m, q)
                    if q['state'] == 'needs_query':
                        self.store._put(db, 'wb_question', q['id'], q)
                if self._candidate_ready(m, q):
                    q.update(state="backlog", stage="等待研究", updated_at=time.time())
                    self.store._put(db, "wb_question", q["id"], q)
                    self._event(db, m, "question.auto_queued", {"question_id": q["id"]})
                    self._save(db, m)
            eligible = [q for q in candidates if meetings[q["meeting_id"]]["state"] in RESEARCH_MEETING_STATES
                        and not self._automation_held(meetings[q["meeting_id"]], q)]
            queued_count = sum(q["state"] == "queued" for q in eligible)
            for q in sorted((q for q in eligible if q["state"] == "backlog"), key=lambda q: (q["created_at"], q["id"])):
                if queued_count >= 20:
                    break
                q["state"] = "queued"
                self.store._put(db, "wb_question", q["id"], q)
                queued_count += 1
            if len(running) >= 2:
                return None
            now = time.time()
            # Backlog is a display bound, not a barrier for an urgent request.
            qs = self._order_claim_candidates(
                [q for q in eligible if q["state"] in {"queued", "backlog"}],
                meetings,
                schedule_v2,
                now,
            )
            rcache = {}
            background_running = sum(coordinator_lane(meetings[q["meeting_id"]]) == "background" for q in running)
            realtime_open = None
            for q in qs:
                m = meetings[q["meeting_id"]]
                prio = research_priority(q)
                lane = coordinator_lane(m)
                # While a live meeting is open, imported automatic research may
                # occupy only one slot. Manual/prioritized requests remain explicit overrides.
                if lane == "background" and background_running >= 1 and prio != 0:
                    if realtime_open is None:
                        realtime_open = self._has_realtime_open(db, _recipient_cache=rcache)
                    if realtime_open:
                        continue
                reason = self.blocked_reason(m, q, db=db, _recipient_cache=rcache)
                if reason:
                    if (m.get("mode") != "demo" and not q.get("public_query")
                            and reason in {"未生成公开检索词，请补充后查证", "请先确认可公开发送的检索词"}):
                        q.update(state="needs_query", stage="请补充允许公开发送的检索词，再开始查证")
                        q.pop("progress", None)
                        q.pop("auto_query_pending", None)
                        self.store._put(db, "wb_question", q["id"], q)
                        continue
                    if q.get("stage") != reason:
                        q["stage"] = reason
                        self.store._put(db, "wb_question", q["id"], q)
                    continue
                self._refs(db, m, q["source_refs"])
                local = needs_internal_records(q) and not q.get('web_search_requested')
                segments = (
                    self._ordered_final_utterances(db, m)
                    if local
                    else self._claim_window_segments(db, m, q["source_refs"])
                )
                restricted = m.get('mode') != 'demo' and restricted_meeting_context(segments, q['source_refs'])
                if ((q.get('public_query_origin') == 'model' or q.get('auto_query_pending'))
                        and not q.get('web_search_requested')
                        and not needs_internal_records(q) and (restricted or (
                            m.get('mode') != 'demo' and q.get('public_query') and restrict_public_query(q['public_query'])))):
                    q.update(state='needs_query', stage='请核对并填写允许公开发送的检索词')
                    q.pop('progress', None)
                    q.pop('auto_query_pending', None)
                    self.store._put(db, "wb_question", q["id"], q)
                    continue
                if prio != 0:
                    if lane == "realtime":
                        schedule_v2["realtime_auto_streak"] = min(3, schedule_v2["realtime_auto_streak"] + 1)
                        schedule_v2["realtime_p1_streak"] = min(3, schedule_v2["realtime_p1_streak"] + 1) if prio == 1 else 0
                    else:
                        schedule_v2["realtime_auto_streak"] = 0
                        schedule_v2["bg_p1_streak"] = min(3, schedule_v2["bg_p1_streak"] + 1) if prio == 1 else 0
                    self.store._put(db, SCHEDULE_V2_KIND, pid, schedule_v2)
                self._clear_ephemeral_question(q["id"], m["id"])
                q.update(state="running", stage="searching", started_at=time.time(), lease_id=uid("lease"), error=None, error_details=None)
                q["progress"] = {"generation": q["generation"], "version": q["version"],
                    "started_at": q["started_at"], "updated_at": q["started_at"], "events": [], "sources": []}
                self.store._put(db, "wb_question", q["id"], q)
                self._event(db, m, "research.started", {
                    "question_id": q["id"],
                    **self._diag_attempt_fields(q["version"], q["generation"]),
                })
                self._save(db, m)
                context = self._discussion_context(db, m, q, segments=segments)
                related = self._related_utterances(q, segments, context) if local else []
                q["transcript_dependencies"] = [
                    {"segment_id": ref["segment_id"], "revision": ref["revision"]}
                    for ref in context + related
                ]
                self.store._put(db, "wb_question", q["id"], q)
                return {"meeting": m, "question": {**q, "discussion_context": context or (related[:3] if local else []),
                                                    "related_context": related if context else related[3:],
                                                    "restricted_context": restricted}}
            return None

    def blocked_reason(self, meeting, question=None, *, db=None, _recipient_cache=None):
        if meeting["mode"] == "demo" and meeting["data_scope"] == "synthetic":
            return ""
        caps = self.capabilities
        if not caps.get("model_enabled"):
            return "模型未启用；可继续本地记录"
        permissions = meeting.get("permissions")
        if not self.meeting_model_allowed(db, meeting, _recipient_cache=_recipient_cache):
            return "本会议转写尚未批准发送到当前模型，请重新确认本场授权"
        if question and question.get("id") and not question.get("detection_context"):
            # Old, unchanged manual text and owner-specified query are distinguishable
            # from old model proposals. Do not infer the origin of other free text.
            manual_basis = (question.get("origin") == "manual" and question.get("version") == 1
                            and question.get("title") == question.get("original_title")
                            and (not question.get("public_query") or question.get("public_query_origin") == "owner")
                            and not any(question.get(k) for k in (
                                "external_fact", "grounding_quote", "original_target", "auto_query_pending")))
            if not manual_basis:
                return "旧问题来源未经核对，请查看本场原话后编辑问题与检索词，再开始查证"
        if question is None or (not question.get("web_search_requested") and
                                (needs_internal_records(question) or is_grounded_explanation(question))):
            return ""
        if not caps.get("search_enabled"):
            return "搜索服务尚未配置或批准"
        if not self.meeting_search_allowed(db, meeting, _recipient_cache=_recipient_cache):
            return "本会议尚未批准外部搜索的当前接收方，请重新确认"
        auto_search = permissions and permissions.get("auto_search")
        if question.get("public_query_origin") == "model" and not auto_search:
            return "请先确认可公开发送的检索词"
        if not question.get("public_query"):
            if question.get("auto_query_pending") and auto_search:
                return ""
            return "未生成公开检索词，请补充后查证" if auto_search else "请先确认可公开发送的检索词"
        return ""

    def stage(self, principal, work, stage):
        with self.store.transaction() as db:
            q, m = self._valid_work(db, principal, work)
            self._apply_ephemeral_question(q, consume=True)
            q["stage"] = stage
            progress = q.setdefault("progress", {"events": [], "sources": []})
            now = time.time()
            progress.update(updated_at=now, stage_started_at=now)
            progress["events"] = (progress.get("events", []) + [{"kind": stage, "at": now}])[-16:]
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "research." + stage, {
                "question_id": q["id"],
                **(self._diag_attempt_fields(q["version"], q["generation"]) if stage == "synthesizing" else {}),
            })
            self._save(db, m)

    def progress(self, principal, work, kind, details):
        """Bounded task-local feedback, fenced exactly like final publication.

        Token deltas update in-memory runtime state without hitting SQLite. Raw
        prompts, credentials and model reasoning are never progress payloads.
        """
        if kind in {'model_dispatch_check', 'model_delta'}:
            with self.store.read_transaction() as db:
                q, m = self._valid_work(db, principal, work)
                if m.get("mode") != "demo":
                    require(self.meeting_model_allowed(db, m, work["meeting"]), "查证授权已变更", 403)
                if kind == 'model_dispatch_check':
                    require(not self.blocked_reason(m, q, db=db), "查证授权已变更", 403)
                    if needs_internal_records(q) and not q.get('web_search_requested'):
                        refs = work['question'].get('discussion_context', []) + work['question'].get('related_context', [])
                        self._refs(db, m, refs)
                    return
            now = time.time()
            key = (q["id"], q["version"], q["generation"], q.get("lease_id"))
            with self._ephemeral_lock:
                delta = self._ephemeral_model_deltas.setdefault(key, {})
                for name in ("phase", "mode", "answer_chars", "reasoning_chars", "draft"):
                    if name in details:
                        delta[name] = str(details[name])[:1024] if name == "draft" else details[name]
                delta["last_response_at"] = now
                delta["updated_at"] = now
                if len(self._ephemeral_model_deltas) > 128:
                    cutoff = now - 300
                    for stale_k in [k for k, v in self._ephemeral_model_deltas.items() if k != key and v.get("updated_at", 0) < cutoff]:
                        self._ephemeral_model_deltas.pop(stale_k, None)
                self._ephemeral_q_seq[m["id"]] = self._ephemeral_q_seq.get(m["id"], 0) + 1
                self._bump_ephemeral(m["id"])
            return
        with self.store.transaction() as db:
            q, m = self._valid_work(db, principal, work)
            if m.get("mode") != "demo":
                require(self.meeting_model_allowed(db, m, work["meeting"]), "查证授权已变更", 403)
            self._apply_ephemeral_question(q, consume=True)
            p = q.setdefault("progress", {"events": [], "sources": []})
            now = time.time()
            p["updated_at"] = now
            if kind == 'verified_brief':
                result = validate_result(details)
                by_id = {source['id']: source for source in result['sources']}
                p['verified_brief'] = {'text': result['brief']['short_answer'], 'caveat': result['brief'].get('caveat', ''),
                    'sources': [{'url': by_id[c['source_id']]['url'], 'title': by_id[c['source_id']]['title'],
                                 'quote': c['quote']} for c in result['claims'][:2]]}
                self._event(db, m, 'research.brief_ready', {'question_id': q['id'], 'version': q['version']})
                self._save(db, m)
            elif kind == "generated_public_query":
                query = str(details.get("query", "")).strip()
                require(q.get("auto_query_pending") and m["permissions"].get("auto_search")
                        and 1 <= len(query) <= 128 and not restrict_public_query(query),
                        "未能生成允许外发的公开检索词", 400)
                q["public_query"] = query
                q["public_query_origin"] = "model"
                q.pop("auto_query_pending", None)
            elif kind == "search_query":
                p["query"] = str(details.get("query", ""))[:128]
            elif kind == "sources_ready":
                from live.source_reader import source_url
                sources = []
                for source in details.get("sources", [])[:6]:
                    try:
                        url = source_url(source["url"])
                    except (KeyError, ValueError, TypeError):
                        continue
                    sources.append({"id": str(source.get("id", ""))[:40], "url": url,
                        "title": str(source.get("title", ""))[:300], "excerpt": str(source.get("text", ""))[:240],
                        "retrieved_at": source.get("retrieved_at"), "published_at": source.get("published_at"),
                        "read_status": source.get("read_status", "metadata_only"), "read_method": source.get("read_method")})
                p.update(sources=sources, result_count=max(0, int(details.get("result_count", 0))),
                         source_count=sum(s["read_status"] == "read" for s in sources))
            elif kind.startswith("model_"):
                model = p.setdefault("model", {})
                if kind == "model_queued":
                    model.update(phase="queued", queued_at=now)
                elif kind == "model_timeout_retry":
                    model.update(timeout_retry="queued", timeout_request_id=details.get("request_id"),
                                 phase="queued", request_started_at=None, last_response_at=None, draft="")
                elif kind == "model_request":
                    if model.get("timeout_retry") == "queued":
                        model.update(timeout_retry="sent", retry_request_id=details.get("request_id"))
                    model.update(phase="waiting", request_started_at=now, last_response_at=None,
                                 timeout_seconds=details.get("timeout_seconds"), answer_chars=0, reasoning_chars=0, draft="")
                    model["attempt"] = model.get("attempt", 0) + 1
                elif kind == "model_response":
                    model.update(mode=details.get("mode"), last_response_at=now)
                elif kind == "model_delta":
                    for name in ("phase", "mode", "answer_chars", "reasoning_chars", "draft"):
                        if name in details:
                            # Bound the progress snapshot independently of the published answer.
                            model[name] = str(details[name])[:1024] if name == "draft" else details[name]
                    model["last_response_at"] = now
                elif kind == "model_validating":
                    model.update(phase="validating")
                elif kind == "model_correcting":
                    model.update(phase="correcting", format_corrected=True, draft="")
                else:
                    raise ValueError("unknown research progress")
            else:
                raise ValueError("unknown research progress")
            if kind not in {"model_delta", "model_response"}:
                p["events"] = (p.get("events", []) + [{"kind": kind, "at": now,
                    **({"count": p["source_count"]} if kind == "sources_ready" else {})}])[-16:]
            self.store._put(db, "wb_question", q["id"], q)

    def _valid_work(self, db, principal, work):
        expected = work["question"]
        q = self.store._get(db, "wb_question", expected["id"])
        m = self._meeting(db, principal, q["meeting_id"], True)
        self.store._acl(db, principal, m["project_id"], {"agent"})
        require(m["state"] in RESEARCH_MEETING_STATES and q["state"] == "running"
                and q["generation"] == expected["generation"] and q["version"] == expected["version"]
                and q.get("lease_id") == expected.get("lease_id"), "任务已取消、暂停或更正，忽略晚到结果", 409)
        self._refs(db, m, q["source_refs"] + q.get("transcript_dependencies", []))
        return q, m

    def finish(self, principal, work, result):
        result = validate_result(result)
        with self.store.transaction() as db:
            q, m = self._valid_work(db, principal, work)
            self._apply_ephemeral_question(q, consume=True)
            if m.get("mode") != "demo":
                require(self.meeting_model_allowed(db, m, work["meeting"]), "本场查证授权已变更", 409)
            if work.get("search_used"):
                require(self.meeting_search_allowed(db, m, work["meeting"]), "本场搜索授权已变更，未采用结果", 403)
            if verify_memory := work.get("verify_memory"):
                verify_memory(db, m)
                require(not self.blocked_reason(m, q, db=db), "本场查证尚未授权", 403)
                self._refs(db, m, q["source_refs"] + q.get("transcript_dependencies", []))
            q["answer_context"] = "memory" if work.get("verify_memory") else "no_memory"
            if work.get("memory_entries"):
                q["memory_used"] = work["memory_entries"]
            else:
                q.pop("memory_used", None)
            refs = result.get('meeting_evidence', [])
            work_q = work.get("question", {})
            claimed_dep_revs = {
                r["segment_id"]: r["revision"]
                for r in (work_q.get("source_refs") or [])
                + (work_q.get("transcript_dependencies") or [])
                + (work_q.get("discussion_context") or [])
                + (work_q.get("related_context") or [])
                if isinstance(r, dict) and "segment_id" in r and "revision" in r
            }
            allowed_dep_revs = {
                r["segment_id"]: r["revision"]
                for r in q["source_refs"] + q.get("transcript_dependencies", [])
            }
            for ref in refs:
                sid = ref["segment_id"]
                row_chk = db.execute(
                    "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                    (m['id'] + ':' + sid,),
                ).fetchone()
                require(row_chk is not None, '会中引文发言不存在', 409, code='segment_not_found')
                require(sid in claimed_dep_revs, '会中引文不在本题上下文中', 409, code='segment_not_in_context')
                seg_now = json.loads(row_chk[0])
                min_rev = claimed_dep_revs[sid]
                if (
                    sid in allowed_dep_revs
                    and min_rev <= ref["revision"] < allowed_dep_revs[sid]
                    and seg_now["revision"] == allowed_dep_revs[sid]
                    and seg_now.get("type") == "transcript.final"
                    and not seg_now.get("transcript_disputed")
                    and seg_now.get("asr_refined")
                    and ref["quote"] in seg_now["text"]
                ):
                    ref["revision"] = seg_now["revision"]
                require(
                    min_rev <= ref['revision'] <= seg_now['revision'],
                    '会中引文版本号无效',
                    409,
                    code='invalid_segment_revision',
                )
                if seg_now["revision"] == min_rev:
                    require(
                        seg_now.get("type") == "transcript.final" and not seg_now.get("transcript_disputed"),
                        '会中引文发言不可用',
                        409,
                        code='invalid_segment_state',
                    )
            self._refs(db, m, refs)
            evidence_segments = {}
            for ref in refs:
                segment = self.store._get(db, 'wb_segment', m['id'] + ':' + ref['segment_id'])
                require(ref['quote'] in segment['text'], '会中引文未在转写中找到', 409, code='quote_not_in_transcript')
                evidence_segments[ref['segment_id']] = segment
            result = with_original_evidence(q, result)
            rendered_markdown = render_document(m, q, result, segments=evidence_segments)
            db.execute("DELETE FROM records WHERE kind='wb_question_source_text' AND id=?", (q["id"],))
            if result.get("sources"):
                result = {**result, "sources": [{k: v for k, v in s.items() if k != "text"} for s in result["sources"]]}
            q.pop("auto_query_pending", None)
            q.pop("lease_id", None)
            q.pop("asr_drift_retries", None)
            q.update(state="insufficient" if result["evidence_status"] == "insufficient" else "completed",
                     stage="publishing", result=result, error=None, error_details=None, updated_at=time.time())
            if q.get("progress"):
                q["progress"].update(finished_at=time.time(), updated_at=time.time())
            did = q["artifact_id"] or uid("document")
            row = db.execute("SELECT data FROM records WHERE kind='wb_document' AND id=?", (did,)).fetchone()
            old = json.loads(row[0]) if row else {}
            doc = {"id": did, "meeting_id": m["id"], "question_id": q["id"], "question_version": q["version"],
                   "path": self.writer_for(m).document_path(m, q), "state": "pending", "basis_stale": False,
                   "question_generation": q["generation"], "meeting_generation": m["generation"],
                   "executor_id": principal["id"],
                   "content": rendered_markdown, "hash": old.get("hash"), "created_at": old.get("created_at", time.time()),
                   "history": old.get("history", []) + ([{"version": old["question_version"], "path": old["path"], "content": old["content"], "hash": old.get("hash")}] if old else [])}
            q["artifact_id"] = did
            self.store._put(db, "wb_document", did, doc)
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "research.completed", {
                "question_id": q["id"],
                "evidence_status": result["evidence_status"],
                **self._diag_attempt_fields(q["version"], q["generation"]),
            })
            self._save(db, m)
            refreshed_learning = bool(m["state"] == "ended" and q["state"] == "completed" and not q.get("memory_used") and refs)
            if refreshed_learning:
                self.business_memory.refresh_learning_sources(db, m)
        self._clear_ephemeral_question(q["id"])
        self.publish(did)
        self._notify_work("learning") if refreshed_learning else self._notify_work()
        return q

    def _release_stale_running_lease(self, db, m, q, *, allow_requeue=False, terminal_code="outcome_unknown", details=None):
        """Release an active `running` lease cleanly without leaving a zombie record or replaying unknown paid work."""
        attempt_version, attempt_generation = q["version"], q["generation"]
        q.pop("lease_id", None)
        q.pop("transcript_dependencies", None)
        if not allow_requeue and terminal_code == "outcome_unknown":
            self._apply_ephemeral_question(q, consume=True)
            q.update(
                state="outcome_unknown",
                generation=q["generation"] + 1,
                stage="outcome_unknown",
                error=failure_message(details) if details else None,
                error_details=details,
                updated_at=time.time(),
            )
            if q.get("progress"):
                q["progress"].update(finished_at=time.time(), updated_at=time.time())
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "research.failed", {
                "question_id": q["id"],
                "code": "outcome_unknown",
                **({"error_details": details} if details else {}),
                **self._diag_attempt_fields(attempt_version, attempt_generation),
            })
            self._save(db, m)
            return False
        surviving_refs = []
        basis_valid = True
        for ref in q.get("source_refs", ()):
            row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (m["id"] + ":" + ref["segment_id"],)).fetchone()
            if not row:
                basis_valid = False
                break
            seg = json.loads(row[0])
            if seg.get("type") != "transcript.final" or seg.get("transcript_disputed"):
                basis_valid = False
                break
            surviving_refs.append({"segment_id": seg["id"], "revision": seg["revision"]})
        if not basis_valid or not surviving_refs:
            q.update(
                state="needs_review",
                basis_stale=True,
                generation=q["generation"] + 1,
                stage="原话已更正，正在重新判断",
                updated_at=time.time(),
            )
            q.pop("progress", None)
            self._mark_document_stale(db, q)
            self.store._put(db, "wb_question", q["id"], q)
            self._save(db, m)
            return False
        q["source_refs"] = surviving_refs
        if q.get("anchor_ref"):
            anchor_sid = q["anchor_ref"].get("segment_id")
            q["anchor_ref"] = next((r for r in surviving_refs if r["segment_id"] == anchor_sid), surviving_refs[0])
        if not allow_requeue:
            final_code = terminal_code or "research_unavailable"
            q.update(
                state="failed",
                generation=q["generation"] + 1,
                stage=final_code,
                error=failure_message(details) if details else None,
                error_details=details,
                updated_at=time.time(),
            )
            if q.get("progress"):
                q["progress"].update(finished_at=time.time(), updated_at=time.time())
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "research.failed", {
                "question_id": q["id"],
                "code": final_code,
                **({"error_details": details} if details else {}),
                **self._diag_attempt_fields(attempt_version, attempt_generation),
            })
            self._save(db, m)
            return False
        retries = int(q.get("asr_drift_retries", 0))
        if retries < 1:
            q.update(
                state="queued",
                generation=q["generation"] + 1,
                asr_drift_retries=retries + 1,
                stage="原话精修已更新，正在重新查证",
                error=None,
                error_details=None,
                updated_at=time.time(),
            )
            q.pop("progress", None)
            q.pop("started_at", None)
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "research.requeued_after_asr", {"question_id": q["id"], "attempt": retries + 1})
            self._save(db, m)
            return True
        q.update(
            state="failed",
            generation=q["generation"] + 1,
            stage="context_invalid",
            error=failure_message(details) if details else None,
            error_details=details,
            updated_at=time.time(),
        )
        if q.get("progress"):
            q["progress"].update(finished_at=time.time(), updated_at=time.time())
        self.store._put(db, "wb_question", q["id"], q)
        self._event(db, m, "research.failed", {
            "question_id": q["id"],
            "code": "context_invalid",
            **({"error_details": details} if details else {}),
            **self._diag_attempt_fields(attempt_version, attempt_generation),
        })
        self._save(db, m)
        return False

    def reap_orphan_research_leases(self, active_lease_ids, claimed_lease_ids):
        """Recover any DB `running` question whose runtime worker task already exited without replaying paid work."""
        if not claimed_lease_ids:
            return 0
        orphan_candidates = set(claimed_lease_ids) - set(active_lease_ids)
        if not orphan_candidates:
            return 0
        reaped = 0
        with self.store.read_transaction() as db:
            rows = db.execute(
                "SELECT data FROM records WHERE kind='wb_question' AND json_extract(data,'$.state')='running'"
            ).fetchall()
        if not rows:
            return 0
        matching = [
            json.loads(r[0]) for r in rows
            if json.loads(r[0]).get("lease_id") in orphan_candidates
        ]
        if not matching:
            return 0
        with self.store.transaction() as db:
            for snap in matching:
                row_q = db.execute("SELECT data FROM records WHERE kind='wb_question' AND id=?", (snap["id"],)).fetchone()
                if not row_q:
                    continue
                q = json.loads(row_q[0])
                if q.get("state") != "running" or q.get("lease_id") not in orphan_candidates:
                    continue
                row_m = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (q["meeting_id"],)).fetchone()
                m = json.loads(row_m[0]) if row_m else None
                if not m or m.get("state") not in RESEARCH_MEETING_STATES:
                    q.pop("lease_id", None)
                    q.pop("transcript_dependencies", None)
                    q.update(state="outcome_unknown", stage="outcome_unknown", generation=q["generation"] + 1, updated_at=time.time())
                    self.store._put(db, "wb_question", q["id"], q)
                else:
                    self._release_stale_running_lease(db, m, q, allow_requeue=False, terminal_code="outcome_unknown")
                reaped += 1
        return reaped

    def fail(self, principal, work, code, details=None):
        requeued = False
        handled_in_except = False
        with self.store.transaction() as db:
            expected = work["question"]
            try:
                q, m = self._valid_work(db, principal, work)
            except LiveError as exc:
                if exc.status == 404:
                    return
                if exc.status == 409:
                    row_q = db.execute("SELECT data FROM records WHERE kind='wb_question' AND id=?", (expected["id"],)).fetchone()
                    if not row_q:
                        return
                    q = json.loads(row_q[0])
                    row_m = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (q["meeting_id"],)).fetchone()
                    m = json.loads(row_m[0]) if row_m else None
                    if (
                        not m
                        or m.get("state") not in RESEARCH_MEETING_STATES
                        or q.get("state") != "running"
                        or q.get("lease_id") != expected.get("lease_id")
                        or q.get("generation") != expected.get("generation")
                        or q.get("version") != expected.get("version")
                    ):
                        return
                    requeued = self._release_stale_running_lease(
                        db,
                        m,
                        q,
                        allow_requeue=(code == "context_invalid"),
                        terminal_code=code,
                        details=details,
                    )
                    handled_in_except = True
                else:
                    raise
            if not handled_in_except:
                if m.get("mode") != "demo" and not self.meeting_model_allowed(db, m, work["meeting"]):
                    self._clear_ephemeral_question(q["id"], m["id"])
                    q.pop("lease_id", None)
                    q.pop("progress", None)
                    q.update(state="paused", stage="本场模型授权已变更，请确认后重试",
                             generation=q["generation"] + 1, updated_at=time.time())
                    self.store._put(db, "wb_question", q["id"], q)
                    self._event(db, m, "research.paused", {"question_id": q["id"]})
                    self._save(db, m)
                    return
                if code == "context_invalid":
                    requeued = self._release_stale_running_lease(
                        db,
                        m,
                        q,
                        allow_requeue=True,
                        terminal_code="context_invalid",
                        details=details,
                    )
                else:
                    self._apply_ephemeral_question(q, consume=True)
                    q.pop("lease_id", None)
                    q.update(state="outcome_unknown" if code == "outcome_unknown" else "failed", stage=code,
                             error=failure_message(details) if details else None, error_details=details, updated_at=time.time())
                    if q.get("progress"):
                        q["progress"].update(finished_at=time.time(), updated_at=time.time())
                    self.store._put(db, "wb_question", q["id"], q)
                    self._event(db, m, "research.failed", {
                        "question_id": q["id"],
                        "code": code,
                        **({"error_details": details} if details else {}),
                        **self._diag_attempt_fields(q["version"], q["generation"]),
                    })
                    self._save(db, m)
        self._clear_ephemeral_question(expected["id"])
        if requeued:
            self._notify_work()

    def require_public_query(self, principal, work, stage="请补充允许公开发送的检索词，再开始查证"):
        with self.store.transaction() as db:
            q, m = self._valid_work(db, principal, work)
            self._clear_ephemeral_question(q["id"], m["id"])
            q.update(state="needs_query", stage=stage, updated_at=time.time())
            q.pop("auto_query_pending", None)
            q.pop("progress", None)
            q.pop("lease_id", None)
            q.pop("started_at", None)
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "question.needs_query", {"question_id": q["id"], "stage": stage})
            self._save(db, m)
            return q

    def _carry_completed_publications(self, db, meeting, pending_docs=None):
        """Carry valid completed output across stop/restart, never across revocation."""
        docs = (
            [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM records WHERE kind='wb_document' AND json_extract(data,'$.meeting_id')=? AND json_extract(data,'$.state') IN ('pending','save_failed')",
                (meeting["id"],),
            )]
            if pending_docs is None else pending_docs
        )
        for doc in docs:
            if doc["state"] in {"pending", "save_failed"} and doc.get("meeting_generation") == meeting["generation"]:
                doc["meeting_generation"] = meeting["generation"] + 1
                self.store._put(db, "wb_document", doc["id"], doc)

    def publish(self, did):
        # The short transaction fences cancellation/revision against filesystem publication.
        with self.store.transaction() as db:
            doc = self.store._get(db, "wb_document", did)
            if doc["state"] == "saved":
                return doc
            if doc["state"] not in {"pending", "save_failed"}:
                return doc
            q = self.store._get(db, "wb_question", doc["question_id"])
            m = self.store._get(db, "wb_meeting", doc["meeting_id"])
            executor = self.store._get(db, "member", doc["executor_id"]) if doc.get("executor_id") else {}
            if (m["state"] not in RESEARCH_MEETING_STATES or m["generation"] != doc.get("meeting_generation")
                    or not executor.get("enabled") or executor.get("role") != "agent" or executor.get("project_id") != m["project_id"]
                    or q["state"] not in {"completed", "insufficient"}
                    or q["generation"] != doc.get("question_generation") or q["version"] != doc["question_version"]):
                doc["state"] = "superseded"
                self.store._put(db, "wb_document", did, doc)
                return doc
            try:
                doc["hash"] = self.writer_for(m).write(doc["path"], doc["content"], doc.get("hash"))
                doc.update(state="saved", saved_at=time.time(), error=None)
            except (OSError, LiveError) as exc:
                conflict = isinstance(exc, LiveError) and exc.details.get("file_conflict")
                doc.update(state="conflict" if conflict else "save_failed",
                           error="人工编辑冲突" if conflict else str(exc) if isinstance(exc, LiveError) else "无法写入目录")
            self.store._put(db, "wb_document", did, doc)
            q["stage"] = "已保存" if doc["state"] == "saved" else doc["error"]
            self.store._put(db, "wb_question", q["id"], q)
            self._event(db, m, "document." + doc["state"], {
                "document_id": did,
                "question_id": q["id"],
                **(self._diag_attempt_fields(q["version"], q["generation"]) if doc["state"] in {"saved", "save_failed"} else {}),
            })
            if doc["state"] == "saved" and (sync := getattr(self, "feishu_sync", None)) is not None:
                sync.enqueue_saved(db, m, q, doc)
            self._save(db, m)
        self.publish_index(doc["meeting_id"])
        return doc

    def _index_snapshot(self, db, mid, reading_refresh, document_refresh, *, optional=False):
        if reading_refresh:
            # The derivative must not create an archive directory or
            # write an index in a no-longer-current meeting folder.
            m = self._read_reading_meeting(db, mid)
            if not m or not self._reading_folder_ready(db, m):
                return
        else:
            try:
                m = self.store._get(db, "wb_meeting", mid)
            except LiveError as exc:
                if optional and exc.status == 404:
                    return
                raise
            if document_refresh and (m["state"] != "ended" or not self._reading_folder_ready(db, m)):
                return
        if not m["directory"] or m["state"] in DELETION_FENCED_STATES:
            return
        doc_rows = db.execute(
            """SELECT dm.path, dm.question_version, dm.state, dm.basis_stale, qm.title
               FROM wb_document_meta AS dm
               LEFT JOIN wb_question_meta AS qm ON qm.id = dm.question_id
               WHERE dm.meeting_id=?
               ORDER BY dm.created_at ASC, dm.id ASC""",
            (mid,),
        ).fetchall()
        lines = [f"# {m['title']}", "", f"会议 ID：{mid}", "", "本目录中的材料用于会议参考，最终判断由人确认。", ""]
        from urllib.parse import quote
        merged = m.get("merged_audio") or {}
        if merged.get("state") == "saved" and merged.get("path"):
            lines += [f"- [完整会议音频 M4A]({quote(Path(merged['path']).name)}) · saved"]
        for recording in m.get("recordings", []):
            label = '会议录音 M4A' if recording.get('archive_state') in {'cleanup', 'cleanup_failed', 'saved'} else '原始音频'
            lines += [f"- [{label} · {recording['source']}]({quote(recording['path'].split('/')[-1])}) · {recording['state']}"]
            if recording.get('raw_path') and recording.get('keep_original_caf'):
                lines += [f"- [原始 CAF · {recording['source']}]({quote(Path(recording['raw_path']).name)})"]
        for kind, label in (("transcript", "全量转录"), ("summary", "会议纪要")):
            base = m.get("base_files", {}).get(kind)
            if kind == "summary" and m.get("summary", {}).get("document_revision"):
                base = m.get("base_files", {}).get("minutes_document")
                if base and base.get("state") == "outdated":
                    lines.append("- 会议已改名，最新纪要请在 Vera 中查看。")
                    continue
                if not base or base.get("state") != "saved":
                    lines.append("- 最新会议纪要保存在 Vera 中。")
                    continue
                if m["summary"].get("document_epoch") != m.get("transcript_revision_epoch", 0):
                    label = "会议纪要（转写已更新）"
            elif kind == "summary" and m.get("summary", {}).get("minutes_v2_revision"):
                base = m.get("base_files", {}).get("minutes_v2")
                if not base or base.get("state") != "saved":
                    lines.append("- 最新会议纪要保存在 Vera 中。")
                    continue
            if (kind == "summary" and base and base["state"] == "save_failed"
                    and db.execute("SELECT 1 FROM records WHERE kind='wb_summary_revision_export' AND id=?", (mid,)).fetchone()):
                lines += ["- 会议纪要修订已保存在应用内，正式文件待写入。"]
                continue
            if base and base["state"] != "stale":
                lines += [f"- [{label}]({quote(base['path'].split('/')[-1])}) · {base['state']}"]
        lines += [""]
        if m.get("audio_import", {}).get("transcript_state") == "saved":
            lines += ["- [会议转写](" + m["audio_import"]["transcript_path"].split("/")[-1] + ")", ""]
        for d_path, d_qver, d_state, d_stale, q_title in doc_rows:
            require(q_title is not None, "对象不存在", 404)
            label = q_title.replace("[", "（").replace("]", "）").replace("\n", " ")
            lines.append(
                f"- [{label}]({quote(d_path.split('/')[-1])}) · v{d_qver} · {d_state}"
                + (" · 依据已更正" if d_stale else "")
            )
        content = "\n".join(lines) + "\n"
        return m, content

    def _publish_archive_index(self, mid, publisher, directory_id, *, expected):
        with ExitStack() as stack:
            with self.store.read_transaction() as db:
                snapshot = self._index_snapshot(db, mid, False, False, optional=True)
                if not snapshot:
                    return
                m, content = snapshot
                if m != expected:
                    return
                paused = m["state"] == "active"
                already_saved = False
                try:
                    already_saved = self._index_current(m, digest(content))
                    if already_saved and not paused:
                        return m["index_state"]
                    writer = self.writer_for(m)
                    directory = stack.enter_context(self._bound_reading_directory(db, m, writer))
                    require(same_persisted_dir_inode(directory_id, directory.identity()), "会议目录已变化", 409)
                except (OSError, LiveError):
                    directory = None
            staged = None
            if directory and not already_saved:
                try:
                    staged = stack.enter_context(prepare_file(
                        writer, directory, f"index-{m['seq']:08d}.md", archive_slot(mid, "index"),
                        content, digest(content)))
                except StageBusy:
                    return
                except (OSError, LiveError):
                    pass
            with self.store.transaction() as db:
                current = self._index_snapshot(db, mid, False, False, optional=True)
                if current != snapshot or self.background_archives is not publisher:
                    return
                if paused:
                    m.pop("transcript_archive_pending", None)
                    m.pop("transcript_archive_reading_refresh", None)
                    if already_saved and directory and directory.still_named() and self._index_current(m, digest(content)):
                        self._save(db, m)
                        return m["index_state"]
                if not self._reading_folder_ready(db, m):
                    staged = None
                return self._save_index(db, m, content, staged=staged, background=True)

    def publish_index(self, mid, *, reading_refresh=False, document_refresh=False):
        with self.store.transaction() as db:
            snapshot = self._index_snapshot(db, mid, reading_refresh, document_refresh)
            if snapshot:
                return self._save_index(db, *snapshot)

    def _index_current(self, m, content_hash):
        return (m.get("index_state") == "saved" and m.get("index_hash") == content_hash
                and m.get("index_path") and self.writer_for(m).path(m["index_path"]).is_file())

    def _save_index(self, db, m, content, *, staged=None, background=False):
        keep = 1 if m.get("state") == "ended" else MAX_ACTIVE_INDEX_SNAPSHOTS
        if not background and self._index_current(m, digest(content)):
            if self._prune_meeting_index_snapshots(m, keep=keep):
                self._save(db, m)
            return m["index_state"]
        try:
            index_path = m["directory"] + f"/index-{m['seq']:08d}.md"
            if background:
                require(staged is not None, "索引暂存失败", 409)
                m["index_hash"] = staged.publish()
            else:
                m["index_hash"] = self.writer_for(m).write(index_path, content)
            m["index_path"] = index_path
            m["index_paths"] = list(dict.fromkeys(m.get("index_paths", []) + [index_path]))
            m["index_state"] = "saved"
            self._prune_meeting_index_snapshots(m, keep=keep)
        except (OSError, LiveError):
            m["index_state"] = "save_failed"
        self._save(db, m)
        return m["index_state"]

    def artifact(self, principal, did):
        with self.store.read_transaction() as db:
            doc = self.store._get(db, "wb_document", did)
            m = self._meeting(db, principal, doc["meeting_id"])
            path = self.writer_for(m).path(doc["path"])
            actual = path.read_text(encoding="utf-8") if path.exists() else None
            return {"document": {**doc, "absolute_path": str(path), "on_disk": actual is not None,
                                  "externally_modified": actual is not None and digest(actual) != doc.get("hash")},
                    "content": actual if actual is not None else doc["content"]}

    def recover(self, publish=True):
        # Registered local publications may be recovered; no model/search request
        # is replayed. Cancelled/revised publications still fail their generation fence.
        if publish:
            if profiles := getattr(self, "speaker_profiles", None):
                profiles.sweep()
            if named := getattr(self, "speaker_named_reading", None):
                named.sweep()
            if cleanup := getattr(self, "speaker_cleanup", None):
                cleanup.recover()
            self._recover_revision_exports()
            with self.store.read_transaction() as db:
                pending = [r[0] for r in db.execute(
                    """SELECT dm.id FROM wb_document_meta AS dm
                       JOIN records AS m ON m.kind='wb_meeting' AND m.id=dm.meeting_id
                       WHERE dm.state IN ('pending','save_failed')
                         AND json_extract(m.data,'$.state') IN ('active','ended')"""
                )]
            for did in pending:
                self.publish(did)
        with self._ephemeral_lock:
            self._ephemeral_levels.clear()
            self._published_level_order.clear()
            self._ephemeral_interims.clear()
            self._interim_seq.clear()
            self._ended_interim_tails.clear()
            self._ephemeral_q_seq.clear()
            self._ephemeral_model_deltas.clear()
            self._ephemeral_seq.clear()
            self._retrans_token_cache.clear()
        interrupted = []
        reading_interrupted_mids = set()
        merged_indices = []
        with self.store.transaction() as db:
            self.business_memory.recover(db)
            if sl := getattr(self, "speaker_local", None):
                sl.recover_in(db)
            if publish:
                self._cleanup_revision_stages(db)
            raw_questions = [
                json.loads(raw_q)
                for (raw_q,) in db.execute(
                    "SELECT data FROM records WHERE kind='wb_question' AND json_extract(data,'$.state') IN ('running','queued','backlog','paused','outcome_unknown')"
                )
            ]
            active_tasks_by_mid = {}
            for (raw_t,) in db.execute(
                "SELECT data FROM records WHERE kind='wb_detection_task' AND json_extract(data,'$.state') IN ('pending','running')"
            ):
                t = json.loads(raw_t)
                active_tasks_by_mid.setdefault(t["meeting_id"], []).append(t)
            pending_docs_by_mid = {}
            for (raw_d,) in db.execute(
                """SELECT d.data FROM wb_document_meta AS dm
                   JOIN records AS d ON d.kind='wb_document' AND d.id=dm.id
                   WHERE dm.state IN ('pending','save_failed')"""
            ):
                d = json.loads(raw_d)
                pending_docs_by_mid.setdefault(d["meeting_id"], []).append(d)
            candidate_mids = (
                {q["meeting_id"] for q in raw_questions}
                | set(active_tasks_by_mid)
                | set(pending_docs_by_mid)
            )
            for sql in (
                "SELECT id FROM records INDEXED BY idx_wb_m_active_del WHERE kind='wb_meeting' AND json_extract(data,'$.state') IN ('active','deleting')",
                "SELECT id FROM records INDEXED BY idx_records_state WHERE kind='wb_meeting' AND json_extract(data,'$.state')='delete_failed'",
                f"SELECT id FROM records INDEXED BY idx_wb_m_summary_state_v2 WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE} AND json_extract(data,'$.summary.state')='running'",
                f"SELECT id FROM records INDEXED BY idx_wb_m_audit_state_v2 WHERE {WB_MEETING_AUDIT_ACTIVE_WHERE} AND json_extract(data,'$.claim_audit.state')='running'",
                f"SELECT id FROM records INDEXED BY idx_wb_m_coord_state_v2 WHERE {WB_MEETING_COORD_ACTIVE_WHERE}",
                f"SELECT id FROM records INDEXED BY idx_wb_m_merged_state_v2 WHERE {WB_MEETING_MERGED_ACTIVE_WHERE} AND json_extract(data,'$.merged_audio.state')='merging'",
                "SELECT id FROM records INDEXED BY idx_records_reading_due WHERE kind='wb_meeting' AND json_extract(data,'$.transcript_reading.state')='pending'",
                f"SELECT id FROM records INDEXED BY idx_wb_m_recover_extra WHERE {WB_MEETING_RECOVER_EXTRA_WHERE}",
            ):
                for (mid,) in db.execute(sql):
                    candidate_mids.add(mid)
            meetings_by_id = self._fetch_meetings_by_ids(db, candidate_mids)
            unfinished_question_mids = set()
            newly_interrupted_question_mids = set()
            for q in raw_questions:
                meeting = meetings_by_id.get(q["meeting_id"])
                if not meeting or meeting["state"] in DELETION_FENCED_STATES:
                    continue
                if q["state"] == "running":
                    q.update(state="outcome_unknown", stage="上次执行被中断，请确认后重试", generation=q["generation"] + 1)
                    self.store._put(db, "wb_question", q["id"], q)
                    newly_interrupted_question_mids.add(q["meeting_id"])
                elif q["state"] in {"queued", "backlog"}:
                    wait_for_public_query(meeting, q)
                    if q['state'] != 'needs_query':
                        q.update(state="paused", resume_queued=True, stage="重启后已暂停，恢复研究后继续", generation=q["generation"] + 1)
                    self.store._put(db, "wb_question", q["id"], q)
                    newly_interrupted_question_mids.add(q["meeting_id"])
                if q["state"] in {"paused", "outcome_unknown"}:
                    unfinished_question_mids.add(q["meeting_id"])
            for m in meetings_by_id.values():
                dirty = False
                if m["state"] in DELETION_FENCED_STATES:
                    new_err = m.get("deletion_error") or "上次删除被中断，请在会议列表重试删除"
                    if m["state"] != "delete_failed" or m.get("deletion_error") != new_err:
                        m.update(state="delete_failed", deletion_error=new_err)
                        self._save(db, m)
                    continue
                reading = m.get("transcript_reading", {})
                if m["state"] in RESEARCH_MEETING_STATES:
                    if m.get("transcript_archive_pending"):
                        if m.get("transcript_archive_reading_refresh"):
                            reading_interrupted_mids.add(m["id"])
                        elif not self._background_live_archive(m):
                            interrupted.append(m["id"])
                    elif reading.get("state") == "pending" and reading.get("needs_original_pass"):
                        reading_interrupted_mids.add(m["id"])
                cap = m.get("capture")
                if not isinstance(cap, dict) or (
                    cap.get("status") != "disconnected"
                    and not (m["state"] == "ended" and cap.get("status") == "stopped")
                ):
                    m["capture"] = {"status": "disconnected"}
                    dirty = True
                for recording in m.get("recordings", []):
                    if recording["state"] in {"recording", "copying", "unavailable"}:
                        try:
                            path = self.writer_for(m).path(recording["path"])
                            recording.update(state="partial" if path.is_file() and path.stat().st_size > 0 else "missing")
                            recording.pop("storage_error", None)
                            interrupted.append(m["id"])
                            dirty = True
                        except (OSError, LiveError):
                            err_msg = "原保存目录不可用，录音是否完整尚未核实；请连接原磁盘后重开应用。"
                            if recording["state"] != "unavailable" or recording.get("storage_error") != err_msg:
                                recording.update(state="unavailable", storage_error=err_msg)
                                dirty = True
                if m.get("summary", {}).get("state") == "running":
                    summary = m["summary"]
                    # Disk publication and SQLite registration are not atomic. Do not
                    # adopt an orphan or replay work after an interrupted registration.
                    summary.setdefault("attempt", {})["file_state"] = "unknown"
                    self._end_attempt(db, m, "outcome_unknown", "outcome_unknown")
                    if not (summary.get("result") or summary.get("has_result")):
                        from live.meeting_archive import final_segments, render_summary
                        self._archive_file(db, m, "summary", render_summary(m, final_segments(self, db, m), status="outcome_unknown"), "03-会议纪要-状态")
                    dirty = True
                if (m.get("claim_audit") or {}).get("state") == "running":
                    audit = m["claim_audit"]
                    audit.update(
                        state="outcome_unknown",
                        updated_at=time.time(),
                        error_details={
                            "stage": "claim_audit",
                            "code": "outcome_unknown",
                            "label": "上次风险审校被中断",
                            "suggestion": "上次执行状态未知，请确认后手动重试风险审校。",
                        },
                    )
                    for key in ("lease_id", "target", "grant_version", "requested_by"):
                        audit.pop(key, None)
                    self._event(db, m, "claim_audit.outcome_unknown", {})
                    dirty = True
                if m.get("audio_import", {}).get("state") == "processing":
                    m["audio_import"].update(state="interrupted", failed_at_ms=m["audio_import"]["processed_ms"], error="应用退出中断了导入；已有转写保留，可重新导入为一场新会议。")
                    dirty = True
                if m.get("audio_retranscription", {}).get("state") == "processing":
                    m["audio_retranscription"].update(state="interrupted", error="重新转写已中断，原话仍可使用。")
                    self._clear_retranscription(db, m["id"])
                    dirty = True
                merged_before = m.get("merged_audio") or {}
                if merged_before.get("state") == "merging" and not merged_before.get("prepared"):
                    dirty = True
                if self.recover_merged_audio(m):
                    merged_indices.append(m["id"])
                if any("deferred_caf" in r for r in m.get("recordings", ())):
                    merged = m.get("merged_audio") or {}
                    if (not merged.get("prepared") and not merged.get("stage")
                            and (not self._merge_candidate(m) or merged.get("state") not in {"pending", "merging"})):
                        try:
                            self._cleanup_deferred_cafs(self.writer_for(m), m)
                            dirty = True
                        except (OSError, LiveError):
                            pass
                recovery_pending = self.recover_detection_tasks(db, m, tasks=active_tasks_by_mid.get(m["id"], ()))
                unfinished = recovery_pending or m["coordinator_state"] in {"running", "pending", "retry_wait"} or m["id"] in unfinished_question_mids
                meeting_pending_docs = pending_docs_by_mid.get(m["id"], ())
                needs_fence_bump = (
                    recovery_pending
                    or m["coordinator_state"] in {"running", "pending", "retry_wait"}
                    or m["id"] in newly_interrupted_question_mids
                    or (unfinished and not m.get("research_paused"))
                    or bool(meeting_pending_docs)
                )
                if m["coordinator_state"] == "running":
                    m["coordinator_state"] = "outcome_unknown"
                    dirty = True
                elif m["coordinator_state"] in {"pending", "retry_wait"}:
                    m["coordinator_state"] = "idle"
                    dirty = True
                if m.pop("coordinator_retry", None) is not None:
                    dirty = True
                if unfinished and needs_fence_bump:
                    self._carry_completed_publications(db, m, pending_docs=meeting_pending_docs)
                    m.update(research_paused=True, generation=m["generation"] + 1)
                    dirty = True
                if dirty:
                    self._save(db, m)
        if publish:
            self._recover_archive_slots()
            for mid in set(interrupted):
                self.archive_meeting(mid)
            for mid in reading_interrupted_mids.difference(interrupted):
                self._refresh_original_for_reading(mid)
        if publish:
            for mid in merged_indices:
                self.finalize_merged_audio(mid)

    def coordinator_work(self, principal, lane=None):
        pid = principal["project_id"]
        now = time.time()
        coord_sql = f"""SELECT data FROM records INDEXED BY idx_wb_m_coord_state_v2
                        WHERE {WB_MEETING_COORD_ACTIVE_WHERE}
                          AND json_extract(data,'$.coordinator_state') IN ('pending','retry_wait')
                          AND json_extract(data,'$.state') IN ('active','ended')
                          AND json_extract(data,'$.project_id')=?
                          AND COALESCE(json_extract(data,'$.research_paused'),0)=0"""
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            rows = db.execute(coord_sql, (pid,)).fetchall()
            if not rows:
                return None
            rcache = {}
            ready = False
            for (raw,) in rows:
                m = json.loads(raw)
                if (lane is not None and coordinator_lane(m) != lane) or m["project_id"] != pid or m["state"] not in RESEARCH_MEETING_STATES or m["research_paused"] or m["coordinator_state"] not in {"pending", "retry_wait"}:
                    continue
                retry = m.get("coordinator_retry", {})
                if m["coordinator_state"] == "retry_wait" and now < retry.get("next_at", 0):
                    continue
                if self.blocked_reason(m, db=db, _recipient_cache=rcache):
                    continue
                if not self.detection_service_ready(m):
                    continue
                ready = True
                break
            if not ready:
                return None
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            meetings = [json.loads(r[0]) for r in db.execute(coord_sql, (pid,))]
            # Within each independent lane, rotate meetings after each batch.
            # Legacy/direct callers still prefer realtime when no lane is given.
            meetings.sort(key=lambda m: (coordinator_lane(m) != "realtime" if lane is None else False,
                                         m.get("last_coordinator_claim_at", 0), m["created_at"], m["id"]))
            rcache = {}
            for m in meetings:
                if (lane is not None and coordinator_lane(m) != lane) or m["project_id"] != pid or m["state"] not in RESEARCH_MEETING_STATES or m["research_paused"] or m["coordinator_state"] not in {"pending", "retry_wait"}:
                    continue
                if self.blocked_reason(m, db=db, _recipient_cache=rcache):
                    continue
                if not self.detection_service_ready(m):
                    continue
                retry = m.get("coordinator_retry", {})
                if m["coordinator_state"] == "retry_wait" and time.time() < retry.get("next_at", 0):
                    continue
                cursor_seq = m["coordinator_cursor"]
                importing = m.get("input_kind") == "audio_file"
                unread_fetch_limit = (IMPORT_MAX_SEGMENTS + 1) if importing else (COORDINATOR_CATCHUP_SEGMENTS + 1)
                unread = [
                    json.loads(r[0]) for r in db.execute(
                        """SELECT s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final'
                             AND sm.transcript_disputed=0 AND sm.event_seq>?
                           ORDER BY sm.event_seq ASC LIMIT ?""",
                        (m["id"], cursor_seq, unread_fetch_limit),
                    )
                ]
                has_more_unread = len(unread) == unread_fetch_limit
                ctx_fetch_limit = 36 if m["mode"] != "demo" else COORDINATOR_MAX_CONTEXT_SEGMENTS
                context_tail = [
                    json.loads(r[0]) for r in db.execute(
                        """SELECT s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final'
                             AND sm.transcript_disputed=0 AND sm.event_seq<=?
                           ORDER BY sm.event_seq DESC LIMIT ?""",
                        (m["id"], cursor_seq, ctx_fetch_limit),
                    )
                ][::-1]
                segments = context_tail + unread

                def has_recent_unread(cutoff):
                    if any(min(s.get("first_received_at", s["received_at"]), s["received_at"]) > cutoff
                           for s in unread):
                        return True
                    # Revisions keep their first receipt time. The most recent
                    # new speech need not be at the end of event_seq order.
                    return has_more_unread and db.execute(
                        """SELECT 1 FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final'
                             AND sm.transcript_disputed=0 AND sm.event_seq>?
                             AND json_extract(s.data,'$.received_at')>?
                             AND coalesce(json_extract(s.data,'$.first_received_at'),
                                          json_extract(s.data,'$.received_at'))>?
                           ORDER BY sm.event_seq DESC LIMIT 1""",
                        (m["id"], unread[-1]["event_seq"], cutoff, cutoff),
                    ).fetchone() is not None

                epochs = m.get("capture_epochs") or {}
                capture_open = m["state"] == "active" and (
                    not epochs or any(not capture_released(ep) for ep in epochs.values())
                )
                dual_pass_live = not importing and m["mode"] != "demo" and (
                    any(ep.get("provider") == "qwen_local" and not capture_released(ep) for ep in epochs.values())
                    or any(r.get("provider") == "qwen_local" and r.get("state") == "recording" for r in m.get("recordings", ()))
                    or any(
                        s.get("provider") == "qwen_local"
                        or s.get("asr_state") in {"pending_refinement", "refined", "fallback_unrefined"}
                        for s in unread
                    )
                    or (has_more_unread and db.execute(
                        f"""SELECT 1 FROM records WHERE {WB_SEG_DUAL_PASS_WHERE}
                            AND {WB_SEG_REORDERED_MID_EXPR}=? AND json_extract(data,'$.event_seq')>?
                            LIMIT 1""",
                        (m["id"], unread[-1]["event_seq"]),
                    ).fetchone() is not None)
                )
                if importing and unread and m.get("audio_import", {}).get("state") == "processing":
                    # Let short fragments coalesce, but do not hold a tail longer
                    # than three seconds. EOF bypasses this wait entirely.
                    if sum(len(s["text"]) for s in unread) < IMPORT_MIN_CHARACTERS and time.time() - unread[0]["received_at"] < 3:
                        if not has_more_unread or db.execute(
                            """SELECT COALESCE(SUM(text_len), 0) FROM wb_segment_meta
                               WHERE meeting_id=? AND type='transcript.final'
                                 AND transcript_disputed=0 AND event_seq>?""",
                            (m["id"], cursor_seq),
                        ).fetchone()[0] < IMPORT_MIN_CHARACTERS:
                            continue
                elif not importing and m["mode"] != "demo" and segments:
                    now_ts = time.time()
                    debounce = self.capabilities.get("debounce_seconds", 0.65)
                    if m["state"] == "active":
                        max_debounce_hold = 3.5 if dual_pass_live else 3
                        if now_ts - m.get("pending_since", 0) < max_debounce_hold:
                            cutoff = now_ts - debounce
                            if (any(min(s.get("first_received_at", s["received_at"]), s["received_at"]) > cutoff
                                    for s in context_tail) or has_recent_unread(cutoff)):
                                continue
                    refinement_hold = (
                        self.capabilities.get("refinement_hold_seconds", 1.5 if (dual_pass_live and debounce > 0) else 1.2)
                        if capture_open
                        else 0.0
                    )
                    if refinement_hold > 0 and unread:
                        last_ctx = context_tail[-1] if context_tail else None
                        hold_candidates = [s for s in (last_ctx, unread[0]) if s is not None]
                        if any(
                            cand.get("asr_state") == "pending_refinement"
                            and now_ts - min(cand.get("first_received_at", cand["received_at"]), cand["received_at"]) < refinement_hold
                            for cand in hold_candidates
                        ):
                            continue
                    coalesce_hold = (
                        self.capabilities.get("coalesce_seconds", 2.2 if debounce > 0 else 0.0)
                        if (capture_open and dual_pass_live)
                        else 0.0
                    )
                    max_coalesce_wait = (
                        self.capabilities.get("max_coalesce_seconds", 3.5 if debounce > 0 else 0.0)
                        if (capture_open and dual_pass_live)
                        else 0.0
                    )
                    if coalesce_hold > 0 and unread:
                        ready_unread = []
                        for s in unread:
                            if (
                                ready_unread
                                and refinement_hold > 0
                                and s.get("asr_state") == "pending_refinement"
                                and now_ts - min(s.get("first_received_at", s["received_at"]), s["received_at"]) < refinement_hold
                            ):
                                break
                            ready_unread.append(s)
                            if len(ready_unread) >= COORDINATOR_REALTIME_BATCH_SEGMENTS:
                                break
                        ready_chars = sum(len(s["text"].strip()) for s in ready_unread)
                        tail_trimmed = ready_unread[-1]["text"].rstrip(_TRAILING_WRAP_CHARS)
                        has_sentence_end = bool(tail_trimmed) and tail_trimmed[-1] in _SENTENCE_END_PUNCT_CHARS
                        is_question_end = bool(tail_trimmed) and tail_trimmed[-1] in {"?", "？"}
                        sentence_ready = (
                            is_question_end
                            or ready_chars >= COORDINATOR_UNPUNCT_MIN_CHARACTERS
                            or (has_sentence_end and ready_chars >= COORDINATOR_SENTENCE_MIN_CHARACTERS)
                            or len(ready_unread) >= COORDINATOR_REALTIME_BATCH_SEGMENTS
                        )
                        if not sentence_ready:
                            oldest_unread_ts = min(
                                unread[0].get("first_received_at", unread[0]["received_at"]),
                                unread[0]["received_at"],
                            )
                            if (
                                now_ts - oldest_unread_ts < max_coalesce_wait
                                and has_recent_unread(now_ts - coalesce_hold)
                            ):
                                continue
                needs_scene_gate = (
                    bool(self.capabilities.get("scene_gate_enabled", False))
                    and m.get("scene_gate") is None
                    and m.get("mode") != "demo"
                    and m.get("data_scope") != "synthetic"
                    and bool(unread)
                )
                if needs_scene_gate:
                    now_sg = time.time()
                    sg_count, total_sg_chars = db.execute(
                        """SELECT COUNT(*), COALESCE(SUM(text_len), 0)
                           FROM wb_segment_meta
                           WHERE meeting_id=? AND type='transcript.final' AND transcript_disputed=0""",
                        (m["id"],),
                    ).fetchone()
                    has_explicit_del = any(is_explicit_delegation_text(s["text"]) for s in unread)
                    if importing:
                        import_done = m.get("audio_import", {}).get("state") != "processing"
                        if not (sg_count >= 24 or total_sg_chars >= 4000 or import_done or has_explicit_del):
                            continue
                    else:
                        if not (
                            sg_count >= 6
                            or total_sg_chars >= 350
                            or has_explicit_del
                            or not capture_open
                            or m["state"] == "ended"
                        ):
                            first_seg_ts = min(
                                min(s.get("first_received_at", s["received_at"]), s["received_at"])
                                for s in segments
                            )
                            if (now_sg - first_seg_ts) < 15.0:
                                continue
                # Reserve recent context before filling a catch-up batch. Only
                # background may be shortened; unread input is never skipped.
                context, context_size = [], 0
                for s in reversed(context_tail):
                    room = COORDINATOR_CONTEXT_CHARACTERS - context_size
                    max_ctx_segs = (
                        COORDINATOR_MAX_CONTEXT_SEGMENTS
                        if (dual_pass_live and context_size < COORDINATOR_MIN_CONTEXT_CHARACTERS)
                        else COORDINATOR_CONTEXT_SEGMENTS
                    )
                    if len(context) >= max_ctx_segs or not room:
                        break
                    if len(s["text"]) > room:
                        if not context:
                            context.append({**s, "text": s["text"][-room:], "truncated": True})
                            context_size += room
                        break
                    context.append(s)
                    context_size += len(s["text"])
                live_batch_cap = COORDINATOR_REALTIME_BATCH_SEGMENTS if dual_pass_live else COORDINATOR_BATCH_SEGMENTS
                catching_up = len(unread) >= max(8, live_batch_cap) or bool(unread and time.time() - unread[0]["received_at"] >= 15)
                batch_limit = IMPORT_MAX_SEGMENTS if importing else COORDINATOR_CATCHUP_SEGMENTS if catching_up else live_batch_cap
                # A dense imported batch may exceed the 12-action schema. Revisit
                # it in small batches rather than exhausting continuations on the
                # same large input. Already created questions remain in context.
                if importing and m.get("coordinator_continuations", 0):
                    batch_limit = COORDINATOR_BATCH_SEGMENTS
                batch_debounce = self.capabilities.get("debounce_seconds", 0.65)
                refinement_hold = (
                    self.capabilities.get("refinement_hold_seconds", 1.5 if (dual_pass_live and batch_debounce > 0) else 1.2)
                    if capture_open
                    else 0.0
                )
                now_batch_ts = time.time()
                batch, size, new_size = [], context_size, 0
                for s in unread:
                    if len(batch) == batch_limit or size + len(s["text"]) > 12000 or (importing and batch and new_size >= IMPORT_BATCH_CHARACTERS):
                        break
                    if (batch and not importing and m["mode"] != "demo" and refinement_hold > 0
                            and s.get("asr_state") == "pending_refinement"
                            and now_batch_ts - min(s.get("first_received_at", s["received_at"]), s["received_at"]) < refinement_hold):
                        break
                    batch.append(s)
                    size += len(s["text"])
                    new_size += len(s["text"])
                cursor = batch[-1]["event_seq"] if len(batch) < len(unread) else m["semantic_seq"]
                if batch and m['mode'] != 'demo':
                    # distinct_utterances processes strictly in ascending event_seq order;
                    # unread segments after batch[-1] can never retroactively dedup context or batch.
                    target_ids = {s['id'] for s in context} | {s['id'] for s in batch}
                    dedup_source = context_tail + batch
                    starts = [s['audio_start_ms'] for s in (*context, *batch) if isinstance(s.get('audio_start_ms'), (int, float))]
                    ends = [s['audio_end_ms'] for s in (*context, *batch) if isinstance(s.get('audio_end_ms'), (int, float))]
                    if starts and ends and len(dedup_source) > len(target_ids) + 32:
                        floor_ms = min(starts) - 60_000
                        ceil_ms = max(ends) + 60_000
                        window = [
                            s for s in dedup_source
                            if s['id'] in target_ids
                            or (
                                (s.get('audio_end_ms') or 0) > floor_ms
                                and (s['audio_start_ms'] if isinstance(s.get('audio_start_ms'), (int, float)) else 0) < ceil_ms
                            )
                        ]
                    else:
                        window = dedup_source
                    kept = {s['id'] for s in distinct_utterances(window)}
                    context = [s for s in context if s['id'] in kept]
                    batch = [s for s in batch if s['id'] in kept]
                    if not batch:
                        m.update(coordinator_cursor=cursor, coordinator_state='pending' if m['semantic_seq'] > cursor else 'idle')
                        self._save(db, m)
                        continue
                work_segments = context[::-1] + batch
                listen_delegation_only = False
                if (m.get("scene_gate") or {}).get("mode") == "listen" and m["mode"] != "demo":
                    sliced = slice_listen_delegation_segments(work_segments, m["coordinator_cursor"])
                    if not sliced:
                        m.update(
                            coordinator_cursor=cursor,
                            coordinator_state="pending" if m["semantic_seq"] > cursor else "idle",
                            coordinator_error=None,
                            coordinator_error_details=None,
                            coordinator_error_message=None,
                            coordinator_continuations=0,
                        )
                        m.pop("coordinator_retry", None)
                        self._save(db, m)
                        continue
                    work_segments = sliced
                    listen_delegation_only = True
                if m["coordinator_state"] == "retry_wait":
                    self._event(db, m, "coordinator.retrying", {"attempt": retry["attempts"], "max_attempts": len(COORDINATOR_RETRY_DELAYS)})
                    retry["state"] = "running"
                m["coordinator_state"] = "running"
                m["last_coordinator_claim_at"] = time.time()
                self._save(db, m)
                batch_text = " ".join(s["text"] for s in batch)
                dense_discussion = (
                    len(batch_text) >= 260
                    or (len(_DENSE_DISCUSSION_RE.findall(batch_text)) >= 2 and len(batch_text) >= 80)
                )
                action_limit = 12 if (importing or len(batch) > live_batch_cap or (dual_pass_live and len(batch) > COORDINATOR_BATCH_SEGMENTS and len(batch_text) >= 260)) else (8 if dense_discussion else 4)
                return {"meeting": m, "cursor": cursor, "segments": work_segments,
                        "lane": coordinator_lane(m),
                        "action_limit": action_limit,
                        "needs_scene_gate": needs_scene_gate,
                        "listen_delegation_only": listen_delegation_only,
                        "questions": sorted(self._items(db, "wb_question", m["id"]), key=lambda q: q["updated_at"])}
        return None

    def refiner_work(self, principal):
        """Claim a small batch of newly finalized ASR segments for Pass-2 terminology refinement."""
        if not self.capabilities.get("live_asr_refinement", False):
            return None
        pid = principal["project_id"]
        active_sql = """SELECT data FROM records INDEXED BY idx_wb_m_active_del
                        WHERE kind='wb_meeting'
                          AND json_extract(data,'$.state') IN ('active','deleting')
                          AND json_extract(data,'$.state')='active'
                          AND json_extract(data,'$.project_id')=?
                          AND COALESCE(json_extract(data,'$.research_paused'),0)=0"""
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            rows = db.execute(active_sql, (pid,)).fetchall()
            if not rows:
                return None
            rcache = {}
            has_unread = False
            for (raw,) in rows:
                m = json.loads(raw)
                if (m["project_id"] != pid or m["state"] != "active"
                        or m.get("data_scope") != "real" or m.get("mode") == "demo"
                        or m.get("research_paused") or m.get("coordinator_state") == "running"
                        or self.blocked_reason(m, db=db, _recipient_cache=rcache)):
                    continue
                cursor = m.get("refiner_cursor", 0)
                if db.execute(
                    """SELECT 1 FROM wb_segment_meta
                       WHERE meeting_id=? AND type='transcript.final'
                         AND transcript_disputed=0 AND event_seq>?
                       LIMIT 1""",
                    (m["id"], cursor),
                ).fetchone():
                    has_unread = True
                    break
            if not has_unread:
                return None
        from live.transcript_refiner import extract_glossary_terms
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            rcache = {}
            meetings = sorted(
                (m for m in (json.loads(r[0]) for r in db.execute(active_sql, (pid,)))
                 if m["project_id"] == pid
                 and m["state"] == "active"
                 and m.get("data_scope") == "real"
                 and m.get("mode") != "demo"
                 and not m.get("research_paused")
                 and m.get("coordinator_state") != "running"
                 and not self.blocked_reason(m, db=db, _recipient_cache=rcache)),
                key=lambda m: (m.get("last_refiner_at", 0), m["created_at"], m["id"]),
            )
            for m in meetings:
                cursor = m.get("refiner_cursor", 0)
                now_refiner_ts = time.time()
                page_cursor = cursor
                last_seen_seq = cursor
                batch = []
                has_pending_refinement = False
                exhausted = False
                page_size = 16
                while len(batch) < 3:
                    rows = db.execute(
                        """SELECT sm.event_seq, s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final'
                             AND sm.transcript_disputed=0 AND sm.event_seq>?
                           ORDER BY sm.event_seq ASC LIMIT ?""",
                        (m["id"], page_cursor, page_size),
                    ).fetchall()
                    if not rows:
                        exhausted = True
                        break
                    for seq, raw in rows:
                        last_seen_seq = seq
                        s = json.loads(raw)
                        if (
                            s.get("asr_state") == "pending_refinement"
                            and now_refiner_ts - min(s.get("first_received_at", s.get("received_at", 0)), s.get("received_at", 0)) < 15.0
                        ):
                            has_pending_refinement = True
                            break
                        if (
                            not s.get("manually_corrected")
                            and not s.get("asr_refined")
                            and s.get("provider") != "qwen_local"
                            and len(s["text"].strip()) >= 4
                        ):
                            batch.append(s)
                            if len(batch) >= 3:
                                break
                    if has_pending_refinement:
                        break
                    if len(batch) >= 3:
                        if len(rows) < page_size and last_seen_seq == rows[-1][0]:
                            exhausted = True
                        break
                    if len(rows) < page_size:
                        exhausted = True
                        break
                    page_cursor = rows[-1][0]
                    page_size = 64
                if last_seen_seq == cursor and not batch:
                    continue
                if not has_pending_refinement and not exhausted:
                    # A late revision has a new event_seq but keeps the older
                    # first_received_at. Pending work can be anywhere in the queue.
                    has_pending_refinement = db.execute(
                        f"""SELECT 1 FROM records WHERE {WB_SEG_DUAL_PASS_WHERE}
                            AND {WB_SEG_REORDERED_MID_EXPR}=? AND json_extract(data,'$.event_seq')>?
                            AND json_extract(data,'$.asr_state')='pending_refinement'
                            AND json_extract(data,'$.received_at')>?
                            AND coalesce(json_extract(data,'$.first_received_at'),
                                         json_extract(data,'$.received_at'))>?
                            LIMIT 1""",
                        (m["id"], last_seen_seq, now_refiner_ts - 15, now_refiner_ts - 15),
                    ).fetchone() is not None
                if has_pending_refinement:
                    continue
                if not batch:
                    m["refiner_cursor"] = last_seen_seq
                    self._save(db, m)
                    continue
                running_seg_ids = {
                    ref["segment_id"]
                    for (raw_q,) in db.execute(
                        """SELECT q.data FROM wb_question_meta AS qm
                           JOIN records AS q ON q.kind='wb_question' AND q.id=qm.id
                           WHERE qm.meeting_id=? AND qm.state='running'""",
                        (m["id"],),
                    )
                    for q in (json.loads(raw_q),)
                    for ref in (q.get("source_refs") or []) + (q.get("transcript_dependencies") or [])
                }
                if any(s["id"] in running_seg_ids for s in batch):
                    continue
                context = [
                    json.loads(r[0]) for r in db.execute(
                        """SELECT s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final'
                             AND sm.transcript_disputed=0 AND sm.event_seq<?
                           ORDER BY sm.event_seq DESC LIMIT 2""",
                        (m["id"], batch[0]["event_seq"]),
                    )
                ][::-1]
                glossary = extract_glossary_terms(self, db, m)
                max_seq = max(s["event_seq"] for s in batch)
                m["last_refiner_at"] = time.time()
                self._save(db, m)
                return {
                    "meeting": m,
                    "cursor": max_seq,
                    "context": context,
                    "segments": batch,
                    "glossary": glossary,
                }
        return None

    def apply_transcript_refinements(self, principal, work, edits):
        """Commit validated Pass-2 ASR repairs and advance refiner_cursor."""
        from live.transcript_refiner import (
            apply_deterministic_glossary_fixes,
            is_substantive_refinement,
            validate_refinement,
        )
        changed_ids = []
        glossary = work.get("glossary", ())
        mid = work["meeting"]["id"]
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            if (m["state"] != "active" or m["generation"] != work["meeting"]["generation"]
                    or not self.meeting_model_allowed(db, m, work["meeting"])):
                return []
            if m.get("coordinator_state") == "running":
                # Coordinator holds an in-flight detection batch; defer without advancing refiner_cursor
                # so no segment revision/generation shifts cause HTTP 409 context_invalid.
                return []
            running_seg_ids = {
                ref["segment_id"]
                for q in self._items(db, "wb_question", mid)
                if q.get("state") == "running"
                for ref in (q.get("source_refs") or []) + (q.get("transcript_dependencies") or [])
            }
            by_id = {s["id"]: s for s in work["segments"]}
            if any(sid in running_seg_ids for sid in by_id):
                return []
            edit_map = {e.segment_id: e for e in edits}
            for sid, old in by_id.items():
                row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (mid + ":" + sid,)).fetchone()
                if not row:
                    continue
                current = json.loads(row[0])
                if current["revision"] != old["revision"] or current.get("manually_corrected") or current.get("asr_refined"):
                    continue
                proposed = edit_map[sid].corrected_text.strip() if sid in edit_map else current["text"]
                proposed = apply_deterministic_glossary_fixes(proposed, glossary)
                if not validate_refinement(current["text"], proposed, glossary, meeting_title=m["title"]):
                    continue
                raw_asr = current.get("raw_asr_text", current["text"])
                already_scanned = current["event_seq"] <= m.get("coordinator_cursor", 0)
                substantive = is_substantive_refinement(current["text"], proposed)
                self._replace_utterance(
                    db, m, current, "asr-refiner",
                    text=proposed, raw_asr_text=raw_asr, asr_refined=True,
                )
                self._refresh_transcript_dependents(
                    db, m, [current],
                    reconsider=(already_scanned and substantive),
                    automatic=True,
                )
                changed_ids.append(sid)
            m["refiner_cursor"] = max(m.get("refiner_cursor", 0), work["cursor"])
            self._save(db, m)
        if changed_ids:
            if m.get("transcript_reading"):
                self._refresh_original_for_reading(mid)
            else:
                self.publish_index(mid)
            self._notify_work()
        return changed_ids

    def validate_coordinator_request(self, principal, work):
        """Recheck authority. Only new optional work also requires scheduling to be active."""
        with self.store.transaction() as db:
            if work.get('detection_task'):
                self._detection_authority(db, principal, work)
                return
            m = self._meeting(db, principal, work["meeting"]["id"])
            require(m["state"] in RESEARCH_MEETING_STATES and m["generation"] == work["meeting"]["generation"], "协调上下文已失效", 409)
            require(self.meeting_model_allowed(db, m, work["meeting"]), "本场问题识别尚未授权", 403)
            self._refs(db, m, [{"segment_id": s["id"], "revision": s["revision"]} for s in work["segments"]])
            if work.get("search_used"):
                require(self.meeting_search_allowed(db, m, work["meeting"]), "本场搜索授权已变更，未采用结果", 403)
            if verify_memory := work.get("verify_memory"):
                verify_memory(db, m)
            return m["state"] == "active" and not m.get("research_paused")

    def validate_memory_research_request(self, principal, work):
        with self.store.transaction() as db:
            q, m = self._valid_work(db, principal, work)
            require(not self.blocked_reason(m, q, db=db) and self.meeting_model_allowed(db, m, work["meeting"]),
                    "本场查证尚未授权", 403)
            work["verify_memory"](db, m)
            self._refs(db, m, q["source_refs"] + q.get("transcript_dependencies", []))

    def commit_decisions(self, principal, work, decisions):
        refresh_index = False
        with self.store.transaction() as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            require(m["state"] in RESEARCH_MEETING_STATES
                    and m["generation"] == work["meeting"]["generation"], "协调上下文已失效", 409)
            if m["mode"] != "demo":
                require(self.meeting_model_allowed(db, m, work["meeting"]), "本场问题识别授权已变更", 409)
            if m["coordinator_cursor"] >= work["cursor"]:
                return  # This exact input was already committed.
            action_limit = work.get("action_limit", 4)
            blocked_actions = []
            progress, refresh_index = self._commit_detection_actions(db, m, work, decisions, blocked_out=blocked_actions)
            # A full response may have more actions to emit for the same input.
            # Preserve its cursor and supply the newly created questions next time.
            effective_non_noop = max(0, sum(a.kind != "no_action" for a in decisions.actions) - len(blocked_actions))
            saturated = effective_non_noop >= action_limit
            next_cursor = m["coordinator_cursor"] if saturated else work["cursor"]
            continuations = m.get("coordinator_continuations", 0) + 1 if saturated else 0
            blocked = saturated and (progress == 0 or continuations >= 3)
            m.update(coordinator_cursor=next_cursor, coordinator_continuations=continuations,
                     coordinator_state="failed" if blocked else "pending" if m["semantic_seq"] > next_cursor else "idle",
                     coordinator_error="continuation_no_progress" if blocked and not progress else "continuation_limit" if blocked else None,
                     coordinator_error_details=None, coordinator_error_message=None)
            m.pop("coordinator_retry", None)
            self._event(db, m, "coordinator.processed", {"cursor": next_cursor, "action_count": len(decisions.actions), "continuation_required": saturated})
            if blocked:
                self._event(db, m, "coordinator.failed", {"code": m["coordinator_error"]})
            self._save(db, m)
        if refresh_index:
            self.publish_index(m["id"])
        self._notify_work()

    def _promote_duplicate_question(self, db, m, question, decision):
        if (decision.kind == "create_question" and not decision.defer_research
                and question.get("state") in UNSTARTED and self._question_basis_valid(db, m, question)):
            if question.get("defer_research") or question.get("request_kind") != "explicit":
                question["defer_research"] = False
                question["request_kind"] = "explicit"
                question["feishu_review_required"] = True
                question["updated_at"] = time.time()

    def _commit_detection_actions(self, db, m, work, decisions, *, blocked_out=None):
        refresh_index = False
        refresh_memory = False
        memory_assisted = bool(work.get("detection_memory_inputs"))
        auto_search = m.get("mode") != "demo" and bool(m.get("permissions", {}).get("auto_search"))
        scene_mode = (m.get("scene_gate") or {}).get("mode")
        action_limit = work.get("action_limit", 4)
        require(len(decisions.actions) <= action_limit, "问题识别动作超过本批上限", 400)
        visible = {(s["id"], s["revision"]) for s in work["segments"]}
        new_evidence = {(s["id"], s["revision"]): s.get("event_seq", work["cursor"]) for s in work["segments"]
                        if s.get("event_seq", work["cursor"]) > work["meeting"]["coordinator_cursor"]}
        known_questions = {q["id"] for q in self._items(db, "wb_question", m["id"])}
        progress = 0
        for decision in decisions.actions:
            if decision.kind == "no_action":
                continue
            refs = [r.model_dump() for r in decision.source_refs]
            require(bool(refs) and all((r["segment_id"], r["revision"]) in visible for r in refs), "模型引用不在输入上下文", 400)
            self._refs(db, m, refs)
            if not any((r["segment_id"], r["revision"]) in new_evidence for r in refs):
                continue
            anchor = max(refs, key=lambda r: new_evidence.get((r["segment_id"], r["revision"]), -1))
            target = decision.original_target.model_dump() if decision.original_target else None
            grounding = {k: v for k in ('grounding_quote', 'external_fact') if (v := getattr(decision, k, ''))}
            if decision.kind in {"create_question", "candidate"}:
                query = decision.public_query if auto_search else ""
                evidence_need = decision.evidence_need
                probe = {"title": decision.title, "grounding_quote": getattr(decision, "grounding_quote", "")}
                promote_mixed = (
                    not memory_assisted
                    and evidence_need == "internal"
                    and is_open_methodology_comparison(probe)
                    and auto_search
                )
                if promote_mixed:
                    evidence_need = "mixed"
                elif evidence_need in {"mixed", "public"} and is_internal_team_evaluation(probe):
                    evidence_need = "internal"
                    query = ""
                elif evidence_need == "mixed" and not query and needs_internal_records(probe) and not is_open_methodology_comparison(probe):
                    evidence_need = "internal"
                recent_dup = self._find_recent_duplicate_question(db, m, decision.title, query, target, evidence_need)
                if recent_dup is not None:
                    if memory_assisted and recent_dup.get("detection_context") != "memory":
                        continue  # Never change a previously independent card with an optional hint.
                    self._promote_duplicate_question(db, m, recent_dup, decision)
                    progress += self._mention_question(db, m, recent_dup, refs, evidence_need, grounding, query)
                    continue
                if decision.kind == "candidate" and (
                    scene_mode == "listen"
                    or (
                        self.capabilities.get("scene_gate_enabled", False)
                        and m["state"] == "active"
                        and evidence_need == "internal"
                        and not memory_assisted
                    )
                ):
                    if blocked_out is not None:
                        blocked_out.append(decision)
                    continue
                created = self._new_question(db, m, decision.title, refs, origin="coordinator", public_query=query,
                    candidate=decision.kind == "candidate", original_target=target, anchor_ref=anchor,
                    evidence_need=evidence_need, grounding=grounding, defer_research=decision.defer_research)
                if memory_assisted:
                    if created["id"] in known_questions and created.get("detection_context") != "memory":
                        continue
                    created["detection_context"] = "memory"
                    self.store._put(db, "wb_question", created["id"], created)
                if promote_mixed and not query and auto_search:
                    created["auto_query_pending"] = True
                    if created["state"] == "needs_query":
                        created.update(state="queued", stage="等待研究")
                    self.store._put(db, "wb_question", created["id"], created)
                if created["id"] not in known_questions:
                    progress += 1
                    known_questions.add(created["id"])
                elif (created["origin"] == "coordinator" and not created["basis_stale"]
                      and created["state"] in UNSTARTED | {"running", "completed", "insufficient"}
                      and created["public_query"] == query):
                    self._promote_duplicate_question(db, m, created, decision)
                    progress += self._mention_question(db, m, created, refs, decision.evidence_need, grounding)
            else:
                q = self.store._get(db, "wb_question", decision.question_id)
                supplied = next((old for old in work["questions"] if old["id"] == q["id"]), None)
                require(supplied is not None and q["meeting_id"] == m["id"], '引用的问题不在本场识别上下文中', 409,
                        code='question_not_found')
                require(q["version"] == decision.expected_version and q["version"] == supplied["version"],
                        '问题已有新版本', 409, code='question_version_stale')
                require(q["generation"] == supplied["generation"], '问题操作状态已变化', 409, code='question_state_stale')
                require(q["state"] not in {"cancelled", "paused", "outcome_unknown"} and not q["basis_stale"],
                        '问题当前状态不允许自动补充', 409, code='question_unavailable')
                if memory_assisted:
                    q["detection_context"] = "memory"
                    self.store._put(db, "wb_question", q["id"], q)
                had_meeting_evidence = q["state"] == "completed" and bool((q.get("result") or {}).get("meeting_evidence"))
                if decision.kind == "cancel_candidate":
                    require(q["state"] == "candidate", "模型只能直接取消尚未批准的候选", 409)
                    q.update(state="cancelled", generation=q["generation"] + 1)
                    q.pop("summary_term_correction", None)
                else:
                    if not decision.scope_changed:
                        query = decision.public_query.strip() if auto_search else ""
                        require(q["title"] == decision.title.strip() and
                                (not query or not q['public_query'] or q['public_query'] == query),
                                "范围未变的补充不能替换问题或检索词", 400, code="question_scope_conflict")
                        require(not target or target_key(target_for({**q, "original_target": target})) == target_key(target_for(q)),
                                "范围未变的补充不能替换原文目标", 400, code="question_scope_conflict")
                        if (decision.answered_in_meeting
                                and not q.get('web_search_requested')
                                and q['state'] in {'candidate', 'queued', 'backlog', 'running', 'completed', 'insufficient'}
                                and anchor not in q['source_refs']):
                            prev_version = q['version']
                            prev_refs = list(q['source_refs'])
                            q['history'].append({k: q[k] for k in ('title', 'version', 'result', 'source_refs', 'public_query')})
                            origin = q.get('anchor_ref') or q['source_refs'][0]
                            combined = q['source_refs'] + [ref for ref in refs if ref not in q['source_refs']]
                            recent = [ref for ref in combined if ref != origin][-11:]
                            q.update(version=q['version'] + 1, generation=q['generation'] + 1, source_refs=[origin, *recent],
                                     last_mention_refs=refs, state='queued', stage='核对会中答复',
                                     manual_requested=False, priority=0,
                                     evidence_need='internal', public_query='',
                                     result=None, error=None, error_details=None, updated_at=time.time())
                            cleared_term = self._sync_summary_term_correction_on_auto_update(
                                db, m, q, previous_version=prev_version, previous_refs=prev_refs, scope_changed=False,
                            )
                            self._clear_ephemeral_question(q['id'], m['id'])
                            q.pop('progress', None)
                            refresh_index = self._mark_document_stale(db, q) or refresh_index
                            self.store._put(db, 'wb_question', q['id'], q)
                            event_payload = {'question_id': q['id'], 'source_refs': refs}
                            if cleared_term:
                                event_payload['summary_term_correction_cleared'] = True
                            self._event(db, m, 'question.answered_in_meeting', event_payload)
                            refresh_memory |= had_meeting_evidence
                            progress += 1
                            continue
                        if (decision.recheck_meeting and q.get('evidence_need') == decision.evidence_need == 'internal'
                                and not q.get('web_search_requested') and q['state'] in {'running', 'completed', 'insufficient'}
                                and anchor not in q['source_refs']):
                            prev_version = q['version']
                            prev_refs = list(q['source_refs'])
                            q['history'].append({k: q[k] for k in ('title', 'version', 'result', 'source_refs', 'public_query')})
                            origin = q.get('anchor_ref') or q['source_refs'][0]
                            combined = q['source_refs'] + [ref for ref in refs if ref not in q['source_refs']]
                            recent = [ref for ref in combined if ref != origin][-11:]
                            q.update(version=q['version'] + 1, generation=q['generation'] + 1, source_refs=[origin, *recent],
                                     last_mention_refs=refs, state='queued', stage='核对新的会中证据',
                                     manual_requested=False, priority=0,
                                     result=None, error=None, error_details=None, updated_at=time.time())
                            cleared_term = self._sync_summary_term_correction_on_auto_update(
                                db, m, q, previous_version=prev_version, previous_refs=prev_refs, scope_changed=False,
                            )
                            self._clear_ephemeral_question(q['id'], m['id'])
                            q.pop('progress', None)
                            refresh_index = self._mark_document_stale(db, q) or refresh_index
                            self.store._put(db, 'wb_question', q['id'], q)
                            event_payload = {'question_id': q['id'], 'source_refs': refs}
                            if cleared_term:
                                event_payload['summary_term_correction_cleared'] = True
                            self._event(db, m, 'question.meeting_evidence_added', event_payload)
                            refresh_memory |= had_meeting_evidence
                            progress += 1
                            continue
                        progress += self._mention_question(db, m, q, refs, decision.evidence_need, grounding, query)
                        continue
                    query = decision.public_query if auto_search else ""
                    if (q["title"] == decision.title.strip() and q["source_refs"] == refs and q["public_query"] == query
                            and q.get("original_target") == target and q.get('evidence_need') == decision.evidence_need):
                        continue
                    if (q["state"] == "running" and q.get("stage") == "synthesizing"
                            and not q.get("manual_requested")
                            and q.get("evidence_need") == decision.evidence_need
                            and target_key(target_for({**q, "original_target": target})) == target_key(target_for(q))):
                        def _scope_entities(title_text, query_text):
                            tokens = {t.lower() for t in _ASR_ENTITY_RE.findall(title_text or "")}
                            tokens |= {
                                t.lower() for t in _ASR_ENTITY_RE.findall(query_text or "")
                                if any(c.isdigit() for c in t) or (t and t[0].isupper())
                            }
                            return tokens
                        old_entities = _scope_entities(q.get("title"), q.get("public_query"))
                        new_entities = _scope_entities(decision.title, query)
                        if new_entities <= old_entities:
                            progress += self._mention_question(db, m, q, refs, decision.evidence_need, grounding, query)
                            continue
                    prev_version = q["version"]
                    prev_refs = list(q["source_refs"])
                    q["history"].append({"title": q["title"], "version": q["version"], "result": q["result"],
                                         "source_refs": q["source_refs"], "public_query": q["public_query"]})
                    q.update(title=decision.title.strip(), version=q["version"] + 1, generation=q["generation"] + 1,
                             source_refs=refs, anchor_ref=anchor, original_target=target, evidence_need=decision.evidence_need,
                             state="candidate" if q["state"] == "candidate" and not m.get("permissions", {}).get("auto_search") else "queued",
                             basis_stale=False, result=None, error=None, error_details=None,
                             manual_requested=False, priority=0, feishu_review_required=True,
                             updated_at=time.time(),
                             public_query=decision.public_query if auto_search else "")
                    self._sync_summary_term_correction_on_auto_update(
                        db, m, q, previous_version=prev_version, previous_refs=prev_refs, scope_changed=True,
                    )
                    self._clear_ephemeral_question(q["id"], m["id"])
                    q.pop("progress", None)
                    q.pop("grounding_quote", None)
                    q.pop("external_fact", None)
                    q.pop("web_search_requested", None)
                    q.update(grounding)
                    q["public_query_origin"] = "model" if q["public_query"] else ""
                    wait_for_public_query(m, q)
                    refresh_index = self._mark_document_stale(db, q) or refresh_index
                self.store._put(db, "wb_question", q["id"], q)
                refresh_memory |= had_meeting_evidence
                progress += 1
        self._update_rolling_state(m, work, decisions.actions)
        if refresh_memory and m["state"] == "ended":
            self.business_memory.refresh_learning_sources(db, m)
        return progress, refresh_index

    @staticmethod
    def _update_rolling_state(meeting, work, actions):
        """Maintain a compact rolling summary of active topic, acronyms, and recent decisions."""
        state = dict(meeting.get("rolling_state") or {})
        terms = dict(state.get("defined_terms") or {})
        conclusions = list(state.get("recent_conclusions") or [])
        cursor = work.get("meeting", {}).get("coordinator_cursor", 0)
        new_segs = [s for s in work.get("segments", []) if s.get("is_new", s.get("event_seq", cursor + 1) > cursor)]
        for seg in new_segs:
            txt = (seg.get("text") or "").strip()
            for match in re.finditer(r"([A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{1,15})\s*(是指|指的是|定义为|全称是|意思是)\s*([^\s，。；！？]{2,24})", txt):
                term, marker, definition = match.group(1).strip(), match.group(2), match.group(3).strip()
                if not _is_valid_rolling_term(term, marker, definition):
                    continue
                terms[term] = definition
            for match in re.finditer(r"([^\s，。；！？]{2,14})(?:简称|缩写为)\s*([A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{1,15})", txt):
                term, definition = match.group(2).strip(), match.group(1).strip()
                if not _is_valid_rolling_term(term, definition=definition):
                    continue
                terms[term] = definition
            if any(marker in txt for marker in ("决定", "确定在", "定在", "最终采用", "结论是", "确认使用")):
                conclusions.append(txt[:90])
        for action in actions:
            if getattr(action, "kind", None) in {"create_question", "candidate"} and getattr(action, "title", ""):
                state["active_topic"] = action.title[:60]
        if not state.get("active_topic") and new_segs:
            state["active_topic"] = new_segs[-1]["text"].strip()[:60]
        if len(terms) > 12:
            for k in list(terms.keys())[:-12]:
                terms.pop(k, None)
        state["defined_terms"] = terms
        state["recent_conclusions"] = conclusions[-5:]
        if state.get("active_topic") or state["defined_terms"] or state["recent_conclusions"]:
            meeting["rolling_state"] = state

    def _find_recent_duplicate_question(self, db, meeting, title, query, target, evidence_need, now=None):
        """Merge coordinator near-duplicate cards created within 60s.

        Preserves identical-title contracts for `_new_question`, requires exact numeric
        sequence parity across titles, and enforces minimum bigram length guards so short
        numbered test fixtures or multi-angle questions about the same topic never collide.
        """
        now_ts = time.time() if now is None else now
        normalized_title = (title or "").strip().rstrip("?？")
        scope = target_key(target_for({"title": title, "public_query": query, "original_target": target}))
        new_ver_pairs = _version_entity_pairs(title, query)
        new_nums = re.findall(r"\d+(?:\.\d+)*", title or "")
        title_entities = _scoped_title_entities(title, "")
        new_grams = _title_bigrams(title)
        candidates = sorted(
            self._items(db, "wb_question", meeting["id"]),
            key=lambda item: item.get("created_at") or 0,
            reverse=True,
        )
        for q in candidates:
            if q.get("origin") != "coordinator" or q.get("basis_stale"):
                continue
            if q.get("state") in {"cancelled", "superseded", "paused", "outcome_unknown"}:
                continue
            age = now_ts - (q.get("created_at") or 0)
            if age < 0 or age > 60:
                continue
            q_title = q.get("title") or ""
            if q_title.strip().rstrip("?？") == normalized_title:
                continue
            if target_key(target_for(q)) != scope:
                continue
            if re.findall(r"\d+(?:\.\d+)*", q_title) != new_nums:
                continue
            q_need = q.get("evidence_need")
            if q_need != evidence_need and not ({q_need, evidence_need} <= {"public", "mixed"}):
                continue
            if new_ver_pairs:
                q_short = ((q.get("result") or {}).get("brief") or {}).get("short_answer") or ""
                q_title_pairs = _version_entity_pairs(q_title, q.get("public_query"))
                q_short_pairs = _version_entity_pairs(q_short) - q_title_pairs
                q_ver_pairs = q_title_pairs | q_short_pairs
                has_spelling_fix = any(
                    nv == ev and _one_edit_away(np, ep) and (np != ep or (ep, ev) in q_short_pairs)
                    for np, nv in new_ver_pairs
                    for ep, ev in q_ver_pairs
                )
                if has_spelling_fix and all(
                    any(nv == ev and _one_edit_away(np, ep) for ep, ev in q_ver_pairs)
                    for np, nv in new_ver_pairs
                ):
                    return q
            q_entities = _scoped_title_entities(q_title, "")
            if title_entities == q_entities and len(new_grams) >= 8:
                q_grams = _title_bigrams(q_title)
                if len(q_grams) >= 8:
                    shared = len(new_grams & q_grams)
                    if shared / min(len(new_grams), len(q_grams)) >= 0.45 or shared / len(new_grams | q_grams) >= 0.35:
                        return q
        return None

    def _sync_summary_term_correction_on_auto_update(
        self, db, meeting, question, *, previous_version, previous_refs, scope_changed
    ):
        """Carry a verified owner term correction across same-scope version bumps; clear on scope/basis drift."""
        term_corr = question.get("summary_term_correction")
        if not isinstance(term_corr, dict):
            return False
        if scope_changed:
            question.pop("summary_term_correction", None)
            return True
        origin_title = (question.get("original_title") or "").strip()
        current_title = (question.get("title") or "").strip()
        prev_ref_keys = {(r["segment_id"], r["revision"]) for r in (previous_refs or [])}
        new_ref_keys = {(r["segment_id"], r["revision"]) for r in (question.get("source_refs") or [])}
        current_segments = final_segments(self, db, meeting)
        current_by_id = {s["id"]: s for s in current_segments}
        other_active = [
            item for item in self._summary_term_corrections(db, meeting, current_segments)
            if item["question_id"] != question["id"]
        ]
        can_carry = (
            term_corr.get("enabled") is True
            and term_corr.get("version") == previous_version
            and question.get("state") not in {"cancelled", "superseded"}
            and not question.get("basis_stale")
            and not has_local_material(question)
            and bool(origin_title)
            and term_corr.get("from_title") == origin_title
            and term_corr.get("confirmed_title") == current_title
            and current_title != origin_title
            and bool(prev_ref_keys)
            and prev_ref_keys <= new_ref_keys
            and _summary_refs_current(question.get("source_refs") or [], current_by_id)
            and _bounded_term_diff_pair(term_corr.get("from_title"), term_corr.get("confirmed_title"), limit=120) is not None
            and len(other_active) < MAX_SUMMARY_TERM_CORRECTIONS
        )
        if can_carry:
            question["summary_term_correction"] = {**term_corr, "version": question["version"]}
            return False
        question.pop("summary_term_correction", None)
        return True

    def _mention_question(self, db, meeting, question, refs, evidence_need=None, grounding=None, public_query=''):
        """Link a same-scope mention without invalidating a paid in-flight run.

        Only unstarted questions absorb new basis. Completed/running answers
        retain exactly the basis actually used; later mentions are audit data.
        """
        # Unstarted jobs can absorb new material without a version bump.
        # A mention alone is audit metadata, not a change to the authorized basis.
        scope = ("source_refs", "public_query", "evidence_need", "grounding_quote", "external_fact")
        before = tuple(question.get(field) for field in scope)
        changed = refs != question.get("last_mention_refs", question["source_refs"])
        if question['state'] in UNSTARTED and evidence_need:
            previous = question.get('evidence_need')
            needs = {previous, evidence_need} - {None, 'explanation'}
            merged = 'mixed' if len(needs) > 1 else next(iter(needs), 'explanation')
            question['evidence_need'] = merged
            if evidence_need in {'public', 'mixed'} and public_query and not question['public_query']:
                question.update(public_query=public_query, public_query_origin='model')
                if question['state'] == 'needs_query':
                    question.update(state='backlog', stage='等待研究')
                changed = True
            wait_for_public_query(meeting, question)
            # Preserve the rationale for the strongest evidence requirement. A
            # later conceptual aside must not replace an existing public fact.
            if grounding and (not question.get('grounding_quote') or merged != previous):
                if len({(r['segment_id'], r['revision']) for r in question['source_refs'] + refs}) <= 12:
                    if merged == evidence_need or (merged == 'mixed' and grounding.get('external_fact')):
                        question.update(grounding)
                        changed = True
            changed = changed or previous != merged
        if changed:
            question["last_mention_refs"] = refs
            if question["state"] in UNSTARTED:
                combined = list(question["source_refs"])
                combined.extend(ref for ref in refs if ref not in combined)
                if len(combined) <= 12:
                    question["source_refs"] = combined
            question["updated_at"] = time.time()
            self._event(db, meeting, "question.mentioned", {"question_id": question["id"], "source_refs": refs,
                                                          "version": question["version"]})
        if before != tuple(question.get(field) for field in scope):
            question["feishu_review_required"] = True
        self.store._put(db, "wb_question", question["id"], question)
        return int(changed)

    def coordinator_failed(self, principal, work, unknown=False, code="request_failed", details=None):
        if work.get('detection_task'):
            return self.detection_recovery_failed(principal, work, details)
        allowed = {"outcome_unknown", "budget_exhausted", "model_contract_invalid", "context_invalid", "request_failed"}
        code = code if code in allowed else "request_failed"
        with self.store.transaction() as db:
            try:
                m = self._meeting(db, principal, work["meeting"]["id"])
            except LiveError as exc:
                if exc.status == 404:
                    return
                raise
            if (m["state"] in RESEARCH_MEETING_STATES and m["generation"] == work["meeting"]["generation"]
                    and m["coordinator_cursor"] < work["cursor"]):
                # A known, locally rejected result can be superseded by newer
                # transcript revisions. Only pure detection has bounded recovery;
                # unknown research/summary calls still require explicit retry.
                attempts = m.get("coordinator_retry", {}).get("attempts", 0)
                # The total semantic cursor can already exceed this batch's cursor
                # when claimed. Backlog is not evidence of a new input revision.
                # Even a real concurrent edit must not bypass bounded recovery.
                retryable = (not unknown and code == "context_invalid") or transient_detection_failure(details)
                changed_input = (not unknown and code == "context_invalid"
                                 and m["semantic_seq"] > work["meeting"]["semantic_seq"])
                recovering = retryable and attempts < len(COORDINATOR_RETRY_DELAYS)
                m["coordinator_state"] = "pending" if recovering and changed_input else "retry_wait" if recovering else "outcome_unknown" if unknown else "failed"
                m["coordinator_error"] = code
                m["coordinator_error_details"] = details
                m["coordinator_error_message"] = failure_message(details) if details else None
                self._event(db, m, "coordinator.failed", {"code": code, **({"error_details": details} if details else {})})
                if recovering:
                    requested = (details or {}).get("retry_after_seconds", 0)
                    delay = 0 if changed_input else max(COORDINATOR_RETRY_DELAYS[attempts], min(300, requested) if type(requested) is int else 0)
                    m["coordinator_retry"] = {"state": "scheduled", "attempts": attempts + 1,
                        "max_attempts": len(COORDINATOR_RETRY_DELAYS), "delay_seconds": delay, "next_at": time.time() + delay}
                    self._event(db, m, "coordinator.retry_scheduled", m["coordinator_retry"])
                elif retryable:
                    m["coordinator_retry"] = {"state": "exhausted", "attempts": attempts,
                        "max_attempts": len(COORDINATOR_RETRY_DELAYS)}
                else:
                    m.pop("coordinator_retry", None)
                self._save(db, m)

    def demo(self, principal, mid):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            require(m["data_scope"] == "synthetic" and m["state"] == "active"
                    and m.get("mode") == "live" and m.get("input_kind") == "live", "仅限空白示例会议", 409)
            permissions = m.get("permissions") or {}
            require(not any(permissions.get(key) for key in ("model", "search", "auto_search")),
                    "播放内置演示前请先关闭本场的文字模型和搜索授权", 409)
            require(not self._items(db, "wb_segment", mid) and not self._items(db, "wb_question", mid), "演示只能加入空的合成会议", 409)
            m["mode"] = "demo"
            self._save(db, m)
        from live.workbench_contracts import Utterance
        self.utterance(principal, mid, Utterance(segment_id="demo-request", text="查一下工作流和智能体的区别，整理佐证即可。"))
        self.utterance(principal, mid, Utterance(segment_id="demo-ordinary", text="我先把下一页的方案展示一下。"))
        return self.snapshot(principal, mid)

    # --- Track 1: Scene Gate Commit & Override ---

    def commit_scene_gate(self, principal, work, mode, quote_option=None):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            require(m["state"] in RESEARCH_MEETING_STATES
                    and m["generation"] == work["meeting"]["generation"], "场景分流上下文已失效", 409)
            if m.get("scene_gate") is not None:
                return dict(m["scene_gate"])
            if mode == "listen" and isinstance(quote_option, dict) and quote_option.get("segment_id"):
                gate = {
                    "mode": "listen",
                    "segment_id": quote_option["segment_id"],
                    "revision": int(quote_option["revision"]),
                    "quote_id": quote_option["id"],
                    "checked_event_seq": int(work["cursor"]),
                    "silenced_from_event_seq": int(work["meeting"]["coordinator_cursor"]),
                    "checked_at": time.time(),
                }
            else:
                gate = {
                    "mode": "work",
                    "segment_id": None,
                    "revision": None,
                    "quote_id": None,
                    "checked_event_seq": int(work["cursor"]),
                    "silenced_from_event_seq": None,
                    "checked_at": time.time(),
                }
            m["scene_gate"] = gate
            self._event(db, m, "scene_gate.decided", {"mode": gate["mode"]})
            self._save(db, m)
            return dict(gate)

    def override_scene_gate(self, principal, mid):
        notify = False
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期，无法切换模式", 409)
            old = dict(m.get("scene_gate") or {})
            silenced_from = old.get("silenced_from_event_seq")
            m["generation"] += 1
            m["scene_gate"] = {
                **old,
                "mode": "user_override_work",
                "overridden_at": time.time(),
            }
            if m["state"] == "active" and not m.get("research_paused"):
                if silenced_from is not None:
                    finals = self._final_utterances(db, m)
                    if finals:
                        min_cursor = finals[-40]["event_seq"] - 1 if len(finals) > 40 else 0
                        rewind_to = max(int(silenced_from), min_cursor)
                        if rewind_to < m["coordinator_cursor"]:
                            m["coordinator_cursor"] = rewind_to
                m.update(
                    coordinator_state="pending" if m["semantic_seq"] > m["coordinator_cursor"] else "idle",
                    coordinator_error=None,
                    coordinator_error_details=None,
                    coordinator_error_message=None,
                    coordinator_continuations=0,
                )
                m.pop("coordinator_retry", None)
                notify = True
            self._event(db, m, "scene_gate.overridden", {"mode": "user_override_work"})
            self._save(db, m)
            result = dict(m["scene_gate"])
        if notify:
            self._notify_work()
        return result

    # --- Track 2: Post-Meeting Claim Audit Lifecycle & API ---

    def _maybe_queue_auto_claim_audit(self, db, m, segments, fingerprint):
        if not self.capabilities.get("claim_audit_enabled", False):
            return False
        if m.get("claim_audit") is not None:
            return False
        if (m.get("scene_gate") or {}).get("mode") == "listen":
            return False
        if m.get("data_scope") == "synthetic":
            return False
        if not distinct_utterances(segments):
            return False
        if self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m):
            return False
        if not (self._auto_summary_enabled(m) and self._summary_allowed(db, m)):
            return False
        self._queue_claim_audit(db, m, fingerprint, trigger="auto")
        return True

    def _queue_claim_audit(self, db, m, fingerprint, *, owner=None, trigger="manual"):
        old = m.get("claim_audit") or {}
        existing_doc_gen = old.get("doc_generation")
        if existing_doc_gen is None:
            doc_row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, m["id"])).fetchone()
            if doc_row:
                existing_doc_gen = int(json.loads(doc_row[0]).get("generation", 0))
            else:
                existing_doc_gen = 0
        if existing_doc_gen:
            from live.speaker_audit_binding import retire_audit_for_replacement

            retire_audit_for_replacement(self, db, m, existing_doc_gen)
        m["claim_audit"] = {
            "state": "pending",
            "generation": int(old.get("generation", 0)) + 1,
            "doc_generation": int(existing_doc_gen),
            "trigger": trigger,
            "fingerprint": old.get("fingerprint"),
            "target": fingerprint,
            "grant_version": _grant_version(m),
            "requested_by": owner or (m.get("permissions") or {}).get("actor_id"),
            "lease_id": "",
            "basis_stale": bool(old.get("basis_stale", False)),
            "p0_count": int(old.get("p0_count", 0)),
            "p1_count": int(old.get("p1_count", 0)),
            "unresolved_p0_count": int(old.get("unresolved_p0_count", 0)),
            "updated_at": time.time(),
            "error_details": None,
        }
        self._event(db, m, "claim_audit.pending", {})

    def _stop_pending_claim_audit(self, db, m):
        audit = m.get("claim_audit") or {}
        if audit.get("state") not in {"pending", "running"}:
            return
        audit.update(
            state="permission_revoked",
            updated_at=time.time(),
            error_details={
                "stage": "claim_audit",
                "code": "permission_revoked",
                "label": "模型授权已关闭",
                "suggestion": "重新开启本场模型授权后可手动重试风险审校。",
            },
        )
        for key in ("lease_id", "target", "grant_version", "requested_by"):
            audit.pop(key, None)
        self._event(db, m, "claim_audit.permission_revoked", {})

    def _invalidate_claim_audit(self, db, m):
        audit = m.get("claim_audit") or {}
        if not audit:
            return
        if audit.get("state") in {"pending", "running"}:
            audit.update(
                state="failed",
                updated_at=time.time(),
                error_details={
                    "stage": "claim_audit",
                    "code": "context_changed",
                    "label": "原话已更新，审校已中止",
                    "suggestion": "请基于最新转写重新运行风险审校。",
                },
            )
            for key in ("lease_id", "target", "grant_version", "requested_by"):
                audit.pop(key, None)
            self._event(db, m, "claim_audit.failed", {})
        if db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, m["id"])).fetchone():
            audit["basis_stale"] = True
            audit["updated_at"] = time.time()

    def get_claim_audit(self, principal, mid):
        with self.store.read_transaction() as db:
            m = self._meeting(db, principal, mid)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期", 409)
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone()
            doc = json.loads(row[0]) if row else None
            from live.speaker_audit_binding import neutral_audit_projection

            hydrated = hydrate_claim_audit_document(self, db, m, doc)
            return neutral_audit_projection(db, principal, m, doc, hydrated,
                                            service=getattr(self, "speaker_audit_binding", None))

    def get_claim_audit_with_etag(self, principal, mid, *, if_none_match=None):
        """HTTP GET /claim-audit handler with strong ETag + 304 and full owner/ACL checks first."""
        ver_before = self.store.sync_external_version()
        with self.store.read_transaction() as db:
            m = self._meeting(db, principal, mid)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期", 409)
            db_path = self.store._resolved_path
            files_sig = database_files_signature(db_path)
            service = getattr(self, "speaker_audit_binding", None)
            has_binding_service = int(service is not None)
            speaker_fence = getattr(self.store, "_speaker_restore_fence", None)
            if speaker_fence is not None:
                from live.speaker_restore_fence import speaker_state_current
                speaker_fence_ok = int(bool(speaker_state_current(self.store, db)))
            else:
                speaker_fence_ok = 1

            def still_current():
                if self.store.sync_external_version() != ver_before:
                    return False
                if database_files_signature(db_path) != files_sig:
                    return False
                if int(getattr(self, "speaker_audit_binding", None) is not None) != has_binding_service:
                    return False
                if speaker_fence is not None:
                    from live.speaker_restore_fence import speaker_state_current
                    if int(bool(speaker_state_current(self.store, db))) != speaker_fence_ok:
                        return False
                return True

            etag_before = (
                '"ca:'
                + digest(
                    encode([
                        self.boot_id,
                        ver_before,
                        files_sig,
                        m["project_id"],
                        mid,
                        principal["id"],
                        principal["role"],
                        has_binding_service,
                        speaker_fence_ok,
                    ])
                )[:32]
                + '"'
            )
            if if_none_match:
                matched = match_if_none_match(if_none_match, etag_before)
                if matched and still_current():
                    return None, matched, True
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone()
            doc = json.loads(row[0]) if row else None
            from live.speaker_audit_binding import neutral_audit_projection

            hydrated = hydrate_claim_audit_document(self, db, m, doc)
            payload = neutral_audit_projection(db, principal, m, doc, hydrated, service=service)
            return payload, (etag_before if still_current() else None), False

    def run_claim_audit(self, principal, mid, *, confirm_replace=False):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期", 409)
            require(m["state"] == "ended", "请先结束会议后再运行会后风险审校", 409)
            segments = distinct_utterances(final_segments(self, db, m, include_disputed=False))
            require(bool(segments), "本场会议没有有效转写内容，无法运行风险审校", 409)
            require(self.capabilities.get("model_enabled"), "请先在设置中配置并启用文字模型", 409)
            require(self._summary_allowed(db, m), "请先开启本场文字模型授权后再运行风险审校", 409)
            audit = m.get("claim_audit") or {}
            require(audit.get("state") not in {"pending", "running"}, "风险审校已在排队或执行中", 409)
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone()
            if row and not confirm_replace:
                existing = json.loads(row[0])
                has_disposed = any(item.get("disposition", "open") != "open" for item in existing.get("items") or [])
                require(
                    not has_disposed,
                    "当前风险审校包含已处置条目，重新审校将替换旧结果，请确认后重试",
                    409,
                    code="claim_audit_confirm_replace_required",
                )
            fingerprint = transcript_fingerprint(final_segments(self, db, m, include_disputed=False))
            self._queue_claim_audit(db, m, fingerprint, owner=principal["id"], trigger="manual")
            self._save(db, m)
            meta = dict(m["claim_audit"])
        self._notify_work()
        return meta

    @staticmethod
    def _validate_claim_audit_doc_generation(doc, audit, expected_generation):
        require(
            audit.get("state") not in {"pending", "running"},
            "风险审校正在重新执行，请完成后再操作",
            409,
        )
        doc_gen = doc.get("generation")
        meta_doc_gen = audit.get("doc_generation")
        require(
            doc_gen == expected_generation
            and (meta_doc_gen is None or meta_doc_gen == expected_generation)
            and (audit.get("state") != "completed" or audit.get("generation") == expected_generation),
            "风险审校结果已更新，请刷新后重试",
            409,
        )

    def claim_audit_item_action(self, principal, mid, item_id, action, expected_generation, *,
                                expected_speaker_binding_version=None):
        require(action in {"ack", "dismiss"}, "不支持的审校处置动作", 400)
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期", 409)
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone()
            require(row is not None, "风险审校结果不存在", 404)
            doc = json.loads(row[0])
            audit = m.get("claim_audit") or {}
            self._validate_claim_audit_doc_generation(doc, audit, expected_generation)
            target_item = next((item for item in doc.get("items") or [] if item.get("id") == item_id), None)
            require(target_item is not None, "审校条目不存在", 404)
            from live.speaker_audit_binding import audit_binding_action_guard, neutral_audit_projection

            bound_service = getattr(self, "speaker_audit_binding", None)
            audit_binding_action_guard(db, principal, m, doc, target_item, action,
                                       expected=expected_speaker_binding_version, service=bound_service)
            require(target_item.get("disposition") != "promoted", "已转为查证的条目不可修改处置状态", 409)
            target_item["disposition"] = "ack" if action == "ack" else "dismissed"
            target_item["updated_at"] = time.time()
            p0, p1, unresolved_p0 = recompute_audit_counts(doc.get("items") or [])
            audit.update(p0_count=p0, p1_count=p1, unresolved_p0_count=unresolved_p0, updated_at=time.time())
            self.store._put(db, CLAIM_AUDIT_RECORD, mid, doc)
            self._event(db, m, "claim_audit.item_action", {"action": action})
            self._save(db, m)
            hydrated = hydrate_claim_audit_document(self, db, m, doc)
            hydrated = neutral_audit_projection(db, principal, m, doc, hydrated, service=bound_service)
            updated_item = next(item for item in hydrated["items"] if item["id"] == item_id)
            return {"item": updated_item, "claim_audit": dict(audit)}

    def promote_claim_audit_item(self, principal, mid, item_id, value):
        created_new = False
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] != "expired", "会议已过期", 409)
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone()
            require(row is not None, "风险审校结果不存在", 404)
            doc = json.loads(row[0])
            audit = m.get("claim_audit") or {}
            self._validate_claim_audit_doc_generation(doc, audit, value.expected_generation)
            target_item = next((item for item in doc.get("items") or [] if item.get("id") == item_id), None)
            require(target_item is not None, "审校条目不存在", 404)
            from live.speaker_audit_binding import audit_binding_action_guard

            audit_binding_action_guard(db, principal, m, doc, target_item, "promote")
            if target_item.get("disposition") == "promoted" and target_item.get("promoted_question_id"):
                q = self.store._get(db, "wb_question", target_item["promoted_question_id"])
                hydrated = hydrate_claim_audit_document(self, db, m, doc)
                hydrated_item = next(item for item in hydrated["items"] if item["id"] == item_id)
                return {"question": q, "item": hydrated_item, "claim_audit": dict(audit)}, 200

            source_refs = list(target_item.get("source_refs") or [])
            if audit.get("basis_stale"):
                for ref in source_refs:
                    seg_row = db.execute(
                        "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                        (mid + ":" + ref["segment_id"],),
                    ).fetchone()
                    seg = json.loads(seg_row[0]) if seg_row else None
                    valid_seg = bool(
                        seg
                        and seg.get("type") == "transcript.final"
                        and not seg.get("transcript_disputed")
                        and seg.get("revision") == ref["revision"]
                    )
                    require(valid_seg, "该条目关联的原话已更正或撤回，请先重新审校后再转为查证", 409,
                            code="claim_audit_source_stale")

            route = target_item.get("route", "clarify")
            evidence_need = route_to_evidence_need(route)
            query = value.public_query.strip()
            needs_public = route in {"public", "mixed"} or bool(value.web_search_requested)
            if needs_public:
                require(bool(query), "请填写允许发往搜索服务的公开检索词", 400)
                require(not restrict_public_query(query), "公开检索词包含内部敏感信息，请脱敏后重试", 400)
                require(self._summary_allowed(db, m), "请先开启本场文字模型授权后再转为查证", 409)
                require(
                    bool((m.get("permissions") or {}).get("search")) and self.meeting_search_allowed(db, m),
                    "请先开启本场联网搜索授权后再转为联网查证",
                    409,
                )
            else:
                if query:
                    require(not restrict_public_query(query), "公开检索词包含内部敏感信息，请脱敏后重试", 400)
                require(self._summary_allowed(db, m), "请先开启本场文字模型授权后再转为查证", 409)

            q = self._new_question(
                db,
                m,
                value.title,
                source_refs,
                origin="claim_audit",
                public_query=query,
                candidate=False,
                evidence_need=evidence_need,
                web_search_requested=value.web_search_requested,
            )
            target_item["disposition"] = "promoted"
            target_item["promoted_question_id"] = q["id"]
            target_item["updated_at"] = time.time()
            p0, p1, unresolved_p0 = recompute_audit_counts(doc.get("items") or [])
            audit.update(p0_count=p0, p1_count=p1, unresolved_p0_count=unresolved_p0, updated_at=time.time())
            self.store._put(db, CLAIM_AUDIT_RECORD, mid, doc)
            self._event(db, m, "claim_audit.promoted", {"question_id": q["id"]})
            self._save(db, m)
            hydrated = hydrate_claim_audit_document(self, db, m, doc)
            hydrated_item = next(item for item in hydrated["items"] if item["id"] == item_id)
            created_new = True
            payload = {"question": q, "item": hydrated_item, "claim_audit": dict(audit)}
        if created_new:
            self._notify_work()
        return payload, 201

    def claim_audit_work(self, principal):
        pid = principal["project_id"]
        audit_sql = f"""SELECT {{cols}} FROM records INDEXED BY idx_wb_m_audit_state_v2
                        WHERE {WB_MEETING_AUDIT_ACTIVE_WHERE}
                          AND json_extract(data,'$.claim_audit.state')='pending'
                          AND json_extract(data,'$.state')='ended'
                          AND json_extract(data,'$.project_id')=?
                          AND COALESCE(json_extract(data,'$.summary.state'), '') NOT IN ('pending','running')"""
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            has_pending = db.execute(audit_sql.format(cols="1") + " LIMIT 1", (pid,)).fetchone()
            if not has_pending:
                return None
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            pending_meetings = sorted(
                (json.loads(raw) for (raw,) in db.execute(audit_sql.format(cols="data"), (pid,))),
                key=lambda m: (m.get("created_at", 0), m["id"]),
            )
            for m in pending_meetings:
                audit = m.get("claim_audit") or {}
                if m["project_id"] != pid or m["state"] != "ended" or audit.get("state") != "pending":
                    continue
                if (m.get("summary") or {}).get("state") in {"pending", "running"}:
                    continue
                if not self._grant_current(db, m, slot_key="claim_audit"):
                    self._stop_pending_claim_audit(db, m)
                    self._save(db, m)
                    continue
                segments = final_segments(self, db, m, include_disputed=False)
                target = audit.get("target") or transcript_fingerprint(segments)
                if not distinct_utterances(segments) or target != transcript_fingerprint(segments):
                    self._invalidate_claim_audit(db, m)
                    self._save(db, m)
                    continue
                lease_id = uid("audit")
                audit.update(state="running", lease_id=lease_id, updated_at=time.time())
                self._event(db, m, "claim_audit.attempt", {"phase": "started"})
                self._save(db, m)
                needs_scene_gate = (
                    bool(self.capabilities.get("scene_gate_enabled", False))
                    and m.get("scene_gate") is None
                    and m.get("mode") != "demo"
                    and m.get("data_scope") != "synthetic"
                    and audit.get("trigger", "auto") == "auto"
                )
                return {
                    "meeting": m,
                    "segments": segments,
                    "fingerprint": target,
                    "lease_id": lease_id,
                    "generation": audit["generation"],
                    "needs_scene_gate": needs_scene_gate,
                }
        return None

    def commit_post_meeting_scene_gate(self, principal, work, mode, quote_option=None):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            audit = m.get("claim_audit") or {}
            segments = final_segments(self, db, m, include_disputed=False)
            require(
                m["state"] == "ended"
                and audit.get("state") == "running"
                and audit.get("lease_id") == work["lease_id"]
                and audit.get("target") == work["fingerprint"]
                and transcript_fingerprint(segments) == work["fingerprint"],
                "风险审校上下文已变化，忽略场景分流结果",
                409,
            )
            if m.get("scene_gate") is None:
                checked_seq = max((int(s.get("event_seq") or 0) for s in segments), default=0)
                if mode == "listen" and isinstance(quote_option, dict) and quote_option.get("segment_id"):
                    gate = {
                        "mode": "listen",
                        "segment_id": quote_option["segment_id"],
                        "revision": int(quote_option["revision"]),
                        "quote_id": quote_option["id"],
                        "checked_event_seq": checked_seq,
                        "silenced_from_event_seq": 0,
                        "checked_at": time.time(),
                    }
                else:
                    gate = {
                        "mode": "work",
                        "segment_id": None,
                        "revision": None,
                        "quote_id": None,
                        "checked_event_seq": checked_seq,
                        "silenced_from_event_seq": None,
                        "checked_at": time.time(),
                    }
                m["scene_gate"] = gate
                self._event(db, m, "scene_gate.decided", {"mode": gate["mode"]})
            gate_state = dict(m["scene_gate"])
            if gate_state.get("mode") == "listen" and audit.get("trigger", "auto") == "auto":
                has_doc = db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, m["id"])).fetchone()
                if not has_doc:
                    m.pop("claim_audit", None)
                else:
                    audit.update(state="idle", updated_at=time.time(), error_details=None)
                    for key in ("lease_id", "target", "grant_version", "requested_by"):
                        audit.pop(key, None)
                self._event(db, m, "claim_audit.skipped", {"reason": "scene_gate_listen"})
            self._save(db, m)
            return gate_state

    def check_claim_audit_work(self, principal, work, *, dispatch=None):
        ctx = self.store.transaction() if dispatch else self.store.read_transaction()
        with ctx as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            audit = m.get("claim_audit") or {}
            require(
                self._grant_current(db, m, work["meeting"], slot_key="claim_audit"),
                "本场模型授权已关闭，已停止后续风险审校请求",
                409,
                code="claim_audit_permission_revoked",
            )
            require(
                m["state"] == "ended"
                and audit.get("state") == "running"
                and audit.get("lease_id") == work["lease_id"]
                and audit.get("target") == work["fingerprint"],
                "风险审校上下文已变化，已停止后续请求",
                409,
            )
            fp, _ = self._cached_transcript_basis(db, m, include_v2_digest=False)
            require(
                fp == work["fingerprint"],
                "风险审校上下文已变化，已停止后续请求",
                409,
            )
            if dispatch:
                self._event(db, m, "claim_audit.attempt", {"dispatch": dispatch})
                self._save(db, m)

    def finish_claim_audit(self, principal, work, *, result=None, error=None, error_details=None):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            audit = m.get("claim_audit") or {}
            if audit.get("state") in {"permission_revoked", "cancelled"}:
                return
            segments = final_segments(self, db, m, include_disputed=False)
            require(
                m["state"] == "ended"
                and audit.get("state") == "running"
                and audit.get("lease_id") == work["lease_id"]
                and audit.get("target") == work["fingerprint"]
                and transcript_fingerprint(segments) == work["fingerprint"],
                "风险审校上下文已变化，忽略旧结果",
                409,
            )
            if not self._grant_current(db, m, work["meeting"], slot_key="claim_audit"):
                result, error, error_details = None, "permission_revoked", {
                    "stage": "claim_audit",
                    "code": "permission_revoked",
                    "label": "模型授权已关闭",
                    "suggestion": "重新开启本场模型授权后可手动重试风险审校。",
                }

            now_ts = time.time()
            if result is not None:
                items = list(result.get("items") or [])[:25]
                p0, p1, unresolved_p0 = recompute_audit_counts(items)
                doc = {
                    "meeting_id": m["id"],
                    "project_id": m["project_id"],
                    "generation": audit["generation"],
                    "truncated_scope_note": result.get("truncated_scope_note"),
                    "items": items,
                }
                self.store._put(db, CLAIM_AUDIT_RECORD, m["id"], doc)
                audit.update(
                    state="completed",
                    doc_generation=audit["generation"],
                    fingerprint=work["fingerprint"],
                    basis_stale=False,
                    p0_count=p0,
                    p1_count=p1,
                    unresolved_p0_count=unresolved_p0,
                    updated_at=now_ts,
                    error_details=None,
                )
                for key in ("lease_id", "target", "grant_version", "requested_by"):
                    audit.pop(key, None)
                self._event(db, m, "claim_audit.completed", {})
            else:
                state = (
                    "permission_revoked"
                    if error == "permission_revoked"
                    else "outcome_unknown"
                    if error == "outcome_unknown"
                    else "failed"
                )
                audit.update(
                    state=state,
                    updated_at=now_ts,
                    error_details=error_details or {
                        "stage": "claim_audit",
                        "code": error or "request_failed",
                        "label": "风险审校未完成",
                        "suggestion": "请稍后重试风险审校。",
                    },
                )
                for key in ("lease_id", "target", "grant_version", "requested_by"):
                    audit.pop(key, None)
                self._event(db, m, "claim_audit." + state, {})
            self._save(db, m)
