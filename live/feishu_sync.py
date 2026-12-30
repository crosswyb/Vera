"""Durable outbound delivery of saved question documents. No CLI runs in a DB transaction.

FeishuSync(store, cli): settings(principal), save(principal, value), recent(principal),
retry(principal, job_id, *, confirm_unknown=False), process_one() -> bool.
save input: {revision,enabled,folder,chat_id}; folder accepts a Feishu URL or token.
settings output: {revision,enabled,folder_token,folder_name,chat_id,chat_name,account_name,account_key}.
recent returns a list of {id,title,state,stage,error,url,...}; state awaiting/queued/running/sent/failed/unknown/cancelled.
"""
# enqueue_test(principal) -> one queued job, using only a fixed synthetic document and saved target.

import hashlib
import json
import math
import secrets
import time
from contextlib import nullcontext
from urllib.parse import urlsplit

from live.artifact_writer import digest
from live.feishu_receipts import RECEIPT, expire, finish_detached, has_expired_receipts
from live.feishu_cli import DOC, FeishuCLI, _plain_markdown, _safe_text, official_url
from live.meeting_references import has_local_material
from live.store import (
    LiveError,
    WB_SEG_REORDERED_MID_EXPR,
    WB_SEG_REORDERED_WHERE,
    encode,
    require,
    uid,
)
from live.source_reader import needs_internal_records, restricted_meeting_context, restricted_speech, restrict_public_query


SETTING = 'wb_feishu_settings'
SETTING_REVISION = 'wb_feishu_settings_revision'
MAX_REVISION = (1 << 53) - 1  # The desktop client round-trips revisions as JavaScript numbers.
JOB = 'wb_feishu_job'
DELIVERY_VERSION = 2  # Earlier jobs did not bind the evidence and the creation receipt.
DEFAULT = dict(revision=0, enabled=False, folder_token='', folder_name='', chat_id='', chat_name='', account_key='', account_name='')
_STRING_SETTING_KEYS = ('folder_token', 'folder_name', 'chat_id', 'chat_name', 'account_key', 'account_name')
_ALLOWED_SETTING_KEYS = frozenset({*DEFAULT.keys(), 'authorized_by'})
# Keep the body solely in the existing saved document. A correction or deletion
# invalidates the reference, and an old version cannot leak through the queue.
TEST_TITLE = '真实交互 · 飞书同步测试'
TEST_BODY = '# 飞书同步测试\n\n这是一份合成查证结果。\n\n> 这是测试摘录。\n\n[示例来源](https://example.org/)\n'


def _row(db, kind, key):
    row = db.execute('SELECT data FROM records WHERE kind=? AND id=?', (kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def _recovery_settings(db, pid, *, missing=False):
    # Keep the revision outside the damaged payload. A repair form itself must
    # not accept a draft from before corruption (including an initial revision 0).
    row = db.execute('SELECT data FROM records WHERE kind=? AND id=?', (SETTING_REVISION, pid)).fetchone()
    if row is None and missing:
        return DEFAULT.copy(), False
    try:
        last = json.loads(row[0])["revision"] if row else None
    except (TypeError, ValueError, KeyError):
        last = None
    if type(last) is not int or not 0 < last < MAX_REVISION:
        # Older installations have only the broken row and small sequential versions.
        last = 1 << 40
    return dict(DEFAULT, revision=last + 1), True


def _parse_settings_row(db, pid):
    """Parse wb_feishu_settings safely, returning (normalized_dict, is_corrupted)."""
    row = db.execute('SELECT data FROM records WHERE kind=? AND id=?', (SETTING, pid)).fetchone()
    if row is None:
        return _recovery_settings(db, pid, missing=True)
    try:
        raw = json.loads(row[0])
    except (ValueError, TypeError):
        return _recovery_settings(db, pid)
    if (not isinstance(raw, dict)
            or not (DEFAULT.keys() <= raw.keys() <= _ALLOWED_SETTING_KEYS)
            or type(raw.get('revision')) is not int or not 0 <= raw['revision'] <= MAX_REVISION
            or type(raw.get('enabled')) is not bool
            or not all(isinstance(raw.get(k), str) for k in _STRING_SETTING_KEYS)
            or ('authorized_by' in raw and raw['authorized_by'] is not None and not isinstance(raw['authorized_by'], str))):
        return _recovery_settings(db, pid)
    return dict(raw), False


def _settings(db, pid):
    settings, _ = _parse_settings_row(db, pid)
    return settings


def _result_signature(question):
    result = question['result']
    fields = ('answer', 'brief', 'claims', 'uncertainty', 'evidence_status', 'original_evidence', 'analysis')
    material = {field: result.get(field) for field in fields}
    material['title'] = question['title']
    source_fields = ('id', 'title', 'url', 'published_at', 'read_status', 'content_hash')
    material['sources'] = []
    for source in result.get('sources', []):
        stamp = {field: source.get(field) for field in source_fields}
        method = source.get('read_method')
        # Preserve build86's signature for old jobs. New evidence mechanisms
        # (especially extracts) must invalidate a stale confirmation on change.
        if method not in (None, 'synthetic_fixture', 'deepseek_search_returned_content', 'tavily_search_returned_raw_content'):
            stamp['read_method'] = method
        material['sources'].append(stamp)
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _automatic(question):
    # manual_requested also changes on edit/retry; request_kind also changes on deduplication.
    if (question.get('defer_research') or question.get('feishu_review_required')
            or question.get('initial_request_kind') != 'explicit'
            or question.get('request_kind') != 'explicit'):
        return False
    if question.get('origin') == 'manual':
        return True
    # A detected question must be anchored in the transcript. Don't infer that
    # a new version of it was authorized merely because the first one was explicit.
    return (question.get('origin') == 'coordinator' and question.get('version') == 1
            and bool(question.get('source_refs')))


def _segment_sort_key(seg):
    seq = seg.get('event_seq')
    seq = 0 if seq is None else seq
    order = seg.get('transcript_order')
    return (seq if order is None else order, seq)


def _is_reordered_segment(seg):
    order = seg.get('transcript_order')
    return order is not None and order != seg.get('event_seq')


def _window_segments_for_ref(db, mid, target, cache=None, *, include_disputed=True):
    """Fetch the exact [-4, +1] window in (transcript_order, event_seq, id) order."""
    order, seq = _segment_sort_key(target)
    target_id = f"{mid}:{target.get('id') or target['segment_id']}"
    meta_filter = "" if include_disputed else " AND transcript_disputed=0"
    record_filter = "" if include_disputed else " AND coalesce(json_extract(data,'$.transcript_disputed'),0)=0"
    if cache is not None:
        reordered_ids = cache.reordered_ids()
    else:
        reordered_ids = frozenset(
            row[0] for row in db.execute(
                f"""SELECT id FROM records INDEXED BY idx_wb_seg_reordered_v2
                    WHERE {WB_SEG_REORDERED_WHERE} AND {WB_SEG_REORDERED_MID_EXPR}=?""",
                (mid,),
            )
        )

    def neighbors(before, count):
        op, direction = ("<", "DESC") if before else (">", "ASC")
        # Ordinary rows have (order, seq) == (event_seq, event_seq). Seek
        # directly to the ID boundary for ties, even if a tie spans many pages.
        if order == seq:
            boundary = f"(event_seq, id) {op} (?, ?)"
            params = (order, target_id)
        else:
            inclusive = "=" if (order < seq) == before else ""
            boundary = f"event_seq {op}{inclusive} ?"
            params = (order,)
        keys = []
        for rec_id, event_seq in db.execute(
            f"""SELECT id, event_seq FROM wb_segment_meta
                WHERE meeting_id=? AND type='transcript.final'{meta_filter} AND {boundary}
                ORDER BY event_seq {direction}, id {direction} LIMIT ?""",
            (mid, *params, count + len(reordered_ids)),
        ):
            if rec_id not in reordered_ids:
                keys.append((event_seq, event_seq, rec_id))
                if len(keys) == count:
                    break

        # NULL is a legacy spelling of zero. Merge its own indexed slice so
        # NULL and literal zero interleave by ID, including at the window edge.
        if (order, seq) == (0, 0) or ((0, 0) < (order, seq)) == before:
            tied = (order, seq) == (0, 0)
            id_filter = f" AND id {op} ?" if tied else ""
            null_params = (mid, target_id) if tied else (mid,)
            remaining = count
            for (rec_id,) in db.execute(
                f"""SELECT id FROM wb_segment_meta
                    WHERE meeting_id=? AND type='transcript.final'{meta_filter}
                      AND event_seq IS NULL{id_filter} ORDER BY id {direction} LIMIT ?""",
                (*null_params, count + len(reordered_ids)),
            ):
                if rec_id not in reordered_ids:
                    keys.append((0, 0, rec_id))
                    remaining -= 1
                    if not remaining:
                        break

        if reordered_ids:
            keys.extend(tuple(row) for row in db.execute(
                f"""SELECT json_extract(data,'$.transcript_order'),
                           coalesce(json_extract(data,'$.event_seq'),0), id
                    FROM records INDEXED BY idx_wb_seg_reordered_v2
                    WHERE {WB_SEG_REORDERED_WHERE}{record_filter}
                      AND {WB_SEG_REORDERED_MID_EXPR}=?
                      AND (json_extract(data,'$.transcript_order'),
                           coalesce(json_extract(data,'$.event_seq'),0), id) {op} (?, ?, ?)
                    ORDER BY 1 {direction}, 2 {direction}, 3 {direction} LIMIT ?""",
                (mid, order, seq, target_id, count),
            ))
        keys.sort(reverse=before)
        return [row[2] for row in keys[:count]]

    before = neighbors(True, 4)[::-1]
    after = neighbors(False, 1)
    loaded = cache.segments_by_key if cache is not None else {}
    needed = [key for key in (*before, *after) if key not in loaded]
    if needed:
        placeholders = ",".join("?" for _ in needed)
        for key, raw in db.execute(
            f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
            needed,
        ):
            loaded[key] = json.loads(raw)
    previous = [loaded[k] for k in before if loaded.get(k)]
    following = [loaded[k] for k in after if loaded.get(k)]
    return [*previous, target, *following]


def _restricted_meeting_context_windowed(db, meeting, refs, *, _cache=None):
    """Exact equivalent of restricted_meeting_context(all_final_segments, refs) using bounded windows."""
    if not refs:
        return False
    mid = meeting['id']
    seen_sids = set()
    for ref in refs:
        sid = ref.get('segment_id')
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        if _cache is not None and sid in _cache.restricted_by_sid:
            if _cache.restricted_by_sid[sid]:
                return True
            continue
        seg_key = f"{mid}:{sid}"
        target = _cache.segment(seg_key) if _cache is not None else _row(db, 'wb_segment', seg_key)
        if not target or target.get('type') != 'transcript.final':
            if _cache is not None:
                _cache.restricted_by_sid[sid] = False
            continue
        window = _window_segments_for_ref(db, mid, target, cache=_cache)
        hit = any(restricted_speech(seg['text']) for seg in window)
        if _cache is not None:
            _cache.restricted_by_sid[sid] = hit
        if hit:
            return True
    return False


class _SnapshotProjectionCache:
    """Per-snapshot read-only cache reusing segments and document hashes without altering validation."""

    def __init__(self, db, meeting, questions_by_id, settings, authorized):
        self.db = db
        self.meeting = meeting
        self.questions_by_id = questions_by_id
        self.settings = settings
        self.authorized = bool(authorized)
        self.target_hash = digest(encode(settings))
        self.docs = {}
        self.segments_by_key = {}
        self.basis_hashes = {}
        self.shareable_results = {}
        self.restricted_by_sid = {}
        self._reordered_ids = None

    def reordered_ids(self):
        if self._reordered_ids is None:
            self._reordered_ids = frozenset(
                r[0] for r in self.db.execute(
                    f"""SELECT id FROM records INDEXED BY idx_wb_seg_reordered_v2
                        WHERE {WB_SEG_REORDERED_WHERE} AND {WB_SEG_REORDERED_MID_EXPR}=?""",
                    (self.meeting['id'],),
                )
            )
        return self._reordered_ids

    def store_segment(self, key, raw):
        seg = self.segments_by_key.get(key)
        if seg is None:
            seg = json.loads(raw)
            self.segments_by_key[key] = seg
        return seg

    def segment(self, key):
        if key not in self.segments_by_key:
            self.segments_by_key[key] = _row(self.db, 'wb_segment', key)
        return self.segments_by_key[key]

    def document(self, doc_id):
        if doc_id not in self.docs:
            doc = _row(self.db, 'wb_document', doc_id)
            content = doc.get('content') if isinstance(doc, dict) else None
            hash_ok = bool(isinstance(doc, dict) and isinstance(content, str) and digest(content) == doc.get('hash'))
            self.docs[doc_id] = (doc, hash_ok)
        return self.docs[doc_id]


def _basis_hash(db, meeting, question, *, _cache=None):
    """Bind the evidence actually used, not later mentions or unrelated minutes."""
    cache_key = (question.get('id'), question.get('version'), question.get('generation'))
    if _cache is not None and cache_key in _cache.basis_hashes:
        return _cache.basis_hashes[cache_key]
    fields = ('origin', 'initial_request_kind', 'request_kind', 'feishu_review_required',
              'state', 'original_target', 'evidence_need', 'public_query', 'public_query_origin',
              'web_search_requested', 'anchor_ref', 'source_refs', 'transcript_dependencies',
              'grounding_quote', 'external_fact', 'result')
    basis = {field: question.get(field) for field in fields}
    basis['data_scope'] = meeting.get('data_scope')
    refs = [*question.get('source_refs', []), *question.get('transcript_dependencies', []),
            *(question.get('result') or {}).get('meeting_evidence', [])]
    if question.get('anchor_ref'):
        refs.append(question['anchor_ref'])
    texts = {}
    for ref in refs:
        sid = ref.get('segment_id')
        if not sid or not ref.get('revision'):
            if _cache is not None:
                _cache.basis_hashes[cache_key] = None
            return None
        seg_key = f"{meeting['id']}:{sid}"
        segment = _cache.segment(seg_key) if _cache is not None else _row(db, 'wb_segment', seg_key)
        if (not segment or segment.get('meeting_id') != meeting['id'] or segment.get('id') != sid
                or segment.get('type') != 'transcript.final' or segment.get('transcript_disputed')
                or segment.get('revision') != ref['revision'] or not segment.get('text')):
            if _cache is not None:
                _cache.basis_hashes[cache_key] = None
            return None
        texts[sid] = segment['text']
    computed = digest(encode([basis, texts]))
    if _cache is not None:
        _cache.basis_hashes[cache_key] = computed
    return computed


def _valid_document(remote_id, url):
    return (isinstance(remote_id, str) and DOC.fullmatch(remote_id) and official_url(url)
            and urlsplit(url).path.rstrip('/') == f'/docx/{remote_id}')


def _receipt_hash(job, payload, remote_id, url):
    # The notification must still refer to the same authorized creation, including
    # the exact body (with any prior revision link) and the selected group.
    return digest(encode([job['id'], job.get('confirmation'), payload, remote_id, url]))


def _notification_hash(job, settings, title, answer):
    # The saved document can have a new retrieval timestamp after a recheck.
    # Only the original, verified link and exact message may be sent again.
    return digest(encode([job['id'], job['signature'], job['receipt_hash'], job['remote_id'],
                          job['url'], settings, title, answer]))


def _approval(job, kind, stage, actor, when, fingerprint=None):
    return dict(kind=kind, stage=stage, actor=actor, at=when,
                revision=job.get('revision'), target_hash=job.get('target_hash'),
                basis_hash=job.get('basis_hash'), doc_hash=job.get('doc_hash'),
                confirmation=fingerprint)


def _approval_history(job):
    """Upgrade only still-provable historical facts; do not backdate a later approval."""
    if 'approvals' in job:
        return list(job['approvals'])
    if job.get('notification_only'):
        history = [dict(kind='unrecorded', stage='document')]
    else:
        history = []
    if job.get('confirmed_by') and job.get('confirmed_at') and job.get('confirmation'):
        stage = 'message' if job.get('notification_only') else 'document'
        history.append(_approval(job, 'manual', stage, job['confirmed_by'], job['confirmed_at'], job['confirmation']))
    elif job.get('mode') == 'auto':
        history.append(_approval(job, 'auto', 'document', None, job['created_at']))
    return history


def _authorized(db, settings, pid):
    owner = _row(db, 'member', settings.get('authorized_by'))
    return (settings.get('enabled') is True and settings.get('account_key') and settings.get('folder_token')
            and owner and owner.get('id') == settings['authorized_by']
            and owner.get('enabled') is True and owner.get('role') == 'owner'
            and owner.get('project_id') == pid)


def project_home_confirmation(db, principal):
    """Distinguish 'self_needs_confirmation' from 'system_cannot_send' for an owner."""
    return _confirmation(db, principal, *_parse_settings_row(db, principal['project_id']))


def _confirmation(db, principal, settings, corrupted):
    pid = principal['project_id']
    if corrupted:
        return dict(status='system_cannot_send', self_needs_confirmation=False, system_cannot_send=True)
    if not settings.get('enabled'):
        return dict(status='none', self_needs_confirmation=False, system_cannot_send=False)
    if not _authorized(db, settings, pid):
        return dict(status='system_cannot_send', self_needs_confirmation=False, system_cannot_send=True)
    if settings.get('authorized_by') != principal['id']:
        return dict(status='self_needs_confirmation', self_needs_confirmation=True, system_cannot_send=False)
    return dict(status='none', self_needs_confirmation=False, system_cannot_send=False)


def _is_meeting_local_only_fenced(db, meeting, *, _cache=None):
    """Hard outbound fence for local_only active meetings and unapproved local_only restricted segments (V3.1 B1)."""
    if not isinstance(meeting, dict):
        return False
    if _cache is not None and getattr(_cache, "_local_only_fenced", None) is not None:
        return _cache._local_only_fenced
    lo = meeting.get("local_only")
    perms = meeting.get("permissions")
    fenced = False
    if lo is True or meeting.get("local_only_mode") is True:
        fenced = True
    elif isinstance(perms, dict) and perms.get("local_only") is True:
        fenced = True
    elif isinstance(lo, dict):
        if lo.get("active") is True or lo.get("state") in {"local_only", "stopping", "pending_verification"}:
            fenced = True
        elif lo.get("allow_post_meeting_restricted_segments") is not True and (
            lo.get("restricted_segment_ids")
            or lo.get("restricted_seq_ranges")
            or lo.get("has_resumed_from_local_only")
        ):
            fenced = True
    if not fenced:
        allow_restricted = isinstance(lo, dict) and lo.get("allow_post_meeting_restricted_segments") is True
        mid = meeting.get("id")
        if not allow_restricted and isinstance(mid, str) and mid and db is not None:
            fenced = (
                db.execute(
                    """SELECT 1 FROM records
                       WHERE kind='wb_segment' AND id>=? AND id<?
                         AND json_extract(data,'$.local_only_restricted')=1
                       LIMIT 1""",
                    (mid + ":", mid + ";"),
                ).fetchone()
                is not None
            )
    if _cache is not None:
        _cache._local_only_fenced = fenced
    return fenced


def _shareable_question(db, meeting, question, *, _cache=None):
    if meeting.get("mode") == "demo":
        return False
    if _is_meeting_local_only_fenced(db, meeting, _cache=_cache):
        return False
    cache_key = (question.get('id'), question.get('version'), question.get('generation'))
    if _cache is not None and cache_key in _cache.shareable_results:
        return _cache.shareable_results[cache_key]
    if (question.get('memory_used') or question.get('detection_context') == 'memory'
            or question.get('answer_context') == 'memory' or has_local_material(question)):
        result_ok = False
    else:
        title = meeting.get('title', '')
        if restrict_public_query(title) or restricted_speech(title):
            result_ok = False
        elif meeting.get('data_scope') == 'synthetic':
            result_ok = True
        elif (meeting.get('data_scope') != 'real' or question.get('detection_context') != 'meeting'
              or question.get('answer_context') != 'no_memory'):
            result_ok = False
        else:
            result = question.get('result') or {}
            if (question.get('evidence_need') != 'public' or result.get('evidence_status') not in {'supported', 'mixed'}
                    or not result.get('claims') or result.get('meeting_evidence')
                    or needs_internal_records({**question, 'evidence_need': None})
                    or restrict_public_query(question.get('public_query', ''))
                    or restrict_public_query(question.get('title', '')) or question.get('defer_research')):
                result_ok = False
            else:
                result_ok = not _restricted_meeting_context_windowed(
                    db, meeting, question.get('source_refs', []), _cache=_cache
                )
    if _cache is not None:
        _cache.shareable_results[cache_key] = result_ok
    return result_ok


def project_meeting_pending(db, meeting, questions_by_id, sync=None):
    """Project valid awaiting/unknown Feishu jobs for one meeting in a single read snapshot."""
    pid = meeting['project_id']
    mid = meeting['id']
    rows = db.execute(
        """SELECT data FROM records
           WHERE kind='wb_feishu_job'
             AND json_extract(data,'$.meeting_id')=?
             AND json_extract(data,'$.project_id')=?
             AND json_extract(data,'$.state') IN ('awaiting','unknown')
           ORDER BY json_extract(data,'$.created_at') DESC, id ASC""",
        (mid, pid),
    ).fetchall()
    if not rows:
        return {}
    candidates = []
    for (raw_job,) in rows:
        job = json.loads(raw_job)
        if not isinstance(job, dict):
            raise ValueError('invalid feishu job payload')
        if (job.get('project_id') != pid or job.get('meeting_id') != mid
                or job.get('state') not in {'awaiting', 'unknown'}):
            continue
        q = questions_by_id.get(job.get('question_id'))
        if (not q or q.get('version') != job.get('version')
                or q.get('generation') != job.get('generation')):
            continue
        candidates.append(job)
    if not candidates:
        return {}
    settings, settings_corrupted = _parse_settings_row(db, pid)
    if settings_corrupted:
        raise ValueError('invalid feishu settings payload')
    authorized = _authorized(db, settings, pid)
    if not authorized:
        return {}
    cache = _SnapshotProjectionCache(db, meeting, questions_by_id, settings, authorized)
    validator = sync if isinstance(sync, FeishuSync) else FeishuSync.__new__(FeishuSync)
    by_question = {}
    for job in candidates:
        if validator._payload(db, job, preview=True, _cache=cache):
            by_question.setdefault(job['question_id'], []).append({
                'job_id': job['id'],
                'state': job['state'],
                'version': job['version'],
                'generation': job['generation'],
            })
    return by_question


class FeishuSync:
    def _shareable(self, db, meeting, question, *, _cache=None):
        return _shareable_question(db, meeting, question, _cache=_cache)

    def __init__(self, store, cli):
        self.store, self.cli = store, cli
        self.on_work_available = None
        self.next_expiry_check = time.monotonic() + 3600
        needed_indexes = (
            'wb_feishu_dispatch',
            'wb_feishu_versions',
            'idx_feishu_job_proj_created',
            'idx_feishu_job_mtg_pending',
            'idx_feishu_job_awaiting',
            'idx_feishu_receipt_proj_del',
            'idx_feishu_receipt_exp',
        )
        with self.store.read_transaction() as db:
            existing = {
                row[0]
                for row in db.execute(
                    """SELECT name FROM sqlite_master WHERE type='index'
                       AND name IN ('wb_feishu_dispatch','wb_feishu_versions',
                                    'idx_feishu_job_proj_created',
                                    'idx_feishu_job_mtg_pending','idx_feishu_job_awaiting',
                                    'idx_feishu_receipt_proj_del',
                                    'idx_feishu_receipt_exp')"""
                )
            }
            has_expired = has_expired_receipts(db, indexed="idx_feishu_receipt_exp" in existing)
        if len(existing) < len(needed_indexes) or has_expired:
            with self.store.transaction() as db:
                if has_expired:
                    expire(db)
                if "wb_feishu_dispatch" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS wb_feishu_dispatch ON records(json_extract(data,'$.state'),json_extract(data,'$.updated_at')) WHERE kind='wb_feishu_job'")
                if "wb_feishu_versions" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS wb_feishu_versions ON records(json_extract(data,'$.question_id'),json_extract(data,'$.revision'),json_extract(data,'$.created_at')) WHERE kind='wb_feishu_job'")
                if "idx_feishu_job_proj_created" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_proj_created ON records(json_extract(data,'$.project_id'), json_extract(data,'$.created_at') DESC, id) WHERE kind='wb_feishu_job'")
                if "idx_feishu_job_mtg_pending" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_mtg_pending ON records(json_extract(data,'$.meeting_id'), json_extract(data,'$.project_id'), json_extract(data,'$.created_at') DESC, id) WHERE kind='wb_feishu_job' AND json_extract(data,'$.state') IN ('awaiting','unknown')")
                if "idx_feishu_job_awaiting" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_job_awaiting ON records(json_extract(data,'$.project_id'), coalesce(json_extract(data,'$.created_at'), 0) DESC, id) WHERE kind='wb_feishu_job' AND json_extract(data,'$.state')='awaiting'")
                if "idx_feishu_receipt_proj_del" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_receipt_proj_del ON records(json_extract(data,'$.project_id'), json_extract(data,'$.deleted_at') DESC, id) WHERE kind='wb_feishu_deleted_receipt'")
                if "idx_feishu_receipt_exp" not in existing:
                    db.execute("CREATE INDEX IF NOT EXISTS idx_feishu_receipt_exp ON records(json_extract(data,'$.expires_at'), id) WHERE kind='wb_feishu_deleted_receipt' AND json_extract(data,'$.expires_at') IS NOT NULL")

    def _notify(self):
        callback = self.on_work_available
        if callback is not None:
            callback()

    def _pin_account(self):
        return self.cli.pin_account() if isinstance(self.cli, FeishuCLI) else nullcontext()

    def public_settings(self, db, principal):
        self.store._acl(db, principal, principal['project_id'], {'owner'})
        settings, corrupted = _parse_settings_row(db, principal['project_id'])
        confirmation = _confirmation(db, principal, settings, corrupted)
        public = {k: v for k, v in settings.items() if k not in {'account_key', 'authorized_by'}}
        return dict(public, confirmation=confirmation, needs_confirmation=confirmation['status'] != 'none')

    def settings(self, principal):
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, principal['project_id'], {'owner'})
            return _settings(db, principal['project_id'])

    def save(self, principal, value):
        pid = principal['project_id']
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {'owner'})
            original, orig_corrupted = _parse_settings_row(db, pid)
        require(isinstance(value, dict) and set(value) <= {'revision', 'enabled', 'folder', 'chat_id'} and
                type(value.get('enabled')) is bool and type(value.get('revision')) is int, '飞书同步设置不完整', 400)
        require(value['revision'] == original['revision'], '设置已更新，请刷新后重试', 409)
        settings = dict(original, enabled=value['enabled'])
        if value['enabled']:
            with self._pin_account():
                account = self.cli.status(verify=True)
                require(account.get('connected') and account.get('account_key'), '请先授权飞书用户账号', 409)
                folder_input = value.get('folder', original['folder_token'])
                chat_input = value.get('chat_id', original['chat_id'])
                require(isinstance(folder_input, str) and 0 < len(folder_input) <= 2048 and
                        isinstance(chat_input, str) and len(chat_input) <= 128, '请检查飞书目录和通知群', 400)
                folder = self.cli.validate_folder(folder_input)
                chat = self.cli.validate_chat(chat_input) if chat_input else {'name': '', 'id': ''}
                settings.update(authorized_by=principal['id'], account_key=account['account_key'], account_name=account.get('account_name') or '',
                                folder_token=folder['token'], folder_name=folder['name'], chat_id=chat['id'], chat_name=chat['name'])
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {'owner'})
            current, current_corrupted = _parse_settings_row(db, pid)
            require(current['revision'] == original['revision'] and current_corrupted == orig_corrupted,
                    '设置已更新，请刷新后重试', 409)
            if settings != original or current_corrupted:
                require(settings['revision'] < MAX_REVISION, '设置版本超出范围，无法保存', 409)
                settings['revision'] += 1
                self.store._put(db, SETTING, pid, settings)
                self.store._put(db, SETTING_REVISION, pid, {'revision': settings['revision']})
                db.execute("""UPDATE records SET data=json_set(data,'$.state','cancelled','$.error',?, '$.updated_at',?)
                              WHERE kind=? AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state') IN ('awaiting','queued','failed')""",
                           ('飞书同步已关闭或目标已变更', time.time(), JOB, pid))
            return settings

    def _insert(self, db, settings, pid, job_id, title, *, state="queued", **refs):
        now = time.time()
        job = dict(id=job_id, project_id=pid, title=title, state=state, stage='document', error='', url='',
                   delivery_version=DELIVERY_VERSION,
                   revision=settings['revision'], target_hash=digest(encode(settings)), created_at=now, updated_at=now, **refs)
        if job.get('mode') == 'auto':
            job['approvals'] = [_approval(job, 'auto', 'document', settings['authorized_by'], now)]
        elif job.get('mode') == 'review':
            job['approvals'] = []
        db.execute('INSERT OR IGNORE INTO records VALUES(?,?,?)', (JOB, job_id, json.dumps(job, ensure_ascii=False)))
        return job

    def enqueue_saved(self, db, meeting, question, document):
        pid = meeting['project_id']
        settings = _settings(db, pid)
        if (not _authorized(db, settings, pid) or document.get('state') != 'saved'
                or document.get('meeting_generation') != meeting.get('generation')
                or document.get('basis_stale') or question.get('basis_stale')
                or not self._shareable(db, meeting, question)):
            return
        basis_hash = _basis_hash(db, meeting, question)
        if not basis_hash:
            return
        automatic = _automatic(question)
        signature = _result_signature(question)
        refs = dict(doc_id=document['id'], doc_hash=document['hash'], version=document['question_version'],
                    generation=document['question_generation'], meeting_generation=document['meeting_generation'])
        # Re-saving a card is not approval to replay it after a target change,
        # a local-only decision, an unknown outcome or an upgrade.
        if db.execute("""SELECT 1 FROM records WHERE kind='wb_feishu_job'
                         AND json_extract(data,'$.question_id')=? AND json_extract(data,'$.generation')=?
                         AND json_extract(data,'$.version')=? AND json_extract(data,'$.doc_id')=? LIMIT 1""",
                      (question['id'], refs['generation'], refs['version'], refs['doc_id'])).fetchone():
            return
        row = db.execute("""SELECT data FROM records WHERE kind='wb_feishu_job' AND json_extract(data,'$.question_id')=?
                            AND json_extract(data,'$.revision')=? ORDER BY json_extract(data,'$.created_at') DESC LIMIT 1""",
                         (question['id'], settings['revision'])).fetchone()
        last = json.loads(row[0]) if row else {}
        # Never retarget a receipt, resurrect a cancellation or transfer manual approval on a re-run.
        if last.get('signature') == signature:
            if (last.get('stage') == 'message' and last.get('notification_hash')
                    and last.get('meeting_id') == meeting['id']
                    and last.get('permissions_hash') == digest(encode(meeting['permissions']))
                    and (last['state'] == 'failed' or (last['state'] == 'awaiting' and last.get('notification_only')))):
                candidate = dict(last, **refs, basis_hash=basis_hash, meeting_state=meeting['state'],
                                 mode='review', state='awaiting', notification_only=True, updated_at=time.time(),
                                 approvals=_approval_history(last))
                for key in ('challenge', 'confirmed_by', 'confirmed_at', 'confirmation'):
                    candidate.pop(key, None)
                if self._payload(db, candidate, preview=True):
                    self.store._put(db, JOB, last['id'], candidate)
                return
            if last['state'] in ('sent', 'unknown'):
                return
            if last['state'] == 'running' or last.get('url'):
                # A write may already have started. Do not enqueue a duplicate or retarget its receipt.
                return
        db.execute("""UPDATE records SET data=json_set(data,'$.state','cancelled','$.error',?)
                      WHERE kind='wb_feishu_job' AND json_extract(data,'$.question_id')=?
                      AND json_extract(data,'$.state')='awaiting'""", ('已有新版，请核对新结果', question['id']))
        self._insert(db, settings, pid, uid('delivery'), question['title'], meeting_id=meeting['id'],
                     question_id=question['id'], signature=signature, basis_hash=basis_hash, **refs,
                     meeting_state=meeting['state'], meeting_title_hash=digest(meeting['title']),
                     permissions_hash=digest(encode(meeting['permissions'])),
                     mode='auto' if automatic else 'review',
                     state='queued' if automatic else 'awaiting')
        if automatic and self.on_work_available is not None:
            self.store.notify_after_commit(db, self._notify)

    def enqueue_test(self, principal):
        pid = principal['project_id']
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {'owner'})
            settings = _settings(db, pid)
            require(_authorized(db, settings, pid), '请先启用并保存飞书同步设置', 409)
            job = self._insert(db, settings, pid, uid('test'), TEST_TITLE, test=True)
        self._notify()
        return job

    def recent(self, principal, *, for_display=False, db=None):
        with self.store.read_transaction() if db is None else nullcontext(db) as db:
            self.store._acl(db, principal, principal['project_id'], {'owner'})
            jobs = [json.loads(row[0]) for row in db.execute(
                    """SELECT data FROM records
                       WHERE kind='wb_feishu_job'
                         AND json_extract(data,'$.project_id')=?
                       ORDER BY json_extract(data,'$.created_at') DESC LIMIT 50""",
                    (principal['project_id'],))]
            if for_display:
                retry_jobs = [job for job in jobs if job['state'] in {'failed', 'unknown'}]
                caches_by_meeting = {}
                test_cache = None
                if retry_jobs:
                    pid = principal['project_id']
                    settings = _settings(db, pid)
                    authorized = bool(_authorized(db, settings, pid))
                    mids = list(dict.fromkeys(
                        job['meeting_id'] for job in retry_jobs
                        if job.get('test') is not True and job.get('meeting_id')
                    ))
                    meetings_by_id = {}
                    if mids:
                        placeholders = ','.join('?' for _ in mids)
                        for mid_key, raw_m in db.execute(
                            f"SELECT id, data FROM records WHERE kind='wb_meeting' AND id IN ({placeholders})",
                            mids,
                        ):
                            meetings_by_id[mid_key] = json.loads(raw_m)
                    qids_by_mid = {}
                    for job in retry_jobs:
                        mid_key = job.get('meeting_id')
                        qid = job.get('question_id')
                        if job.get('test') is not True and mid_key in meetings_by_id and qid:
                            qids_by_mid.setdefault(mid_key, set()).add(qid)
                    for mid_key, meeting in meetings_by_id.items():
                        qids = list(qids_by_mid.get(mid_key, ()))
                        questions_by_id = {}
                        if qids:
                            placeholders = ','.join('?' for _ in qids)
                            for qid_key, raw_q in db.execute(
                                f"SELECT id, data FROM records WHERE kind='wb_question' AND id IN ({placeholders})",
                                qids,
                            ):
                                questions_by_id[qid_key] = json.loads(raw_q)
                        caches_by_meeting[mid_key] = _SnapshotProjectionCache(
                            db, meeting, questions_by_id, settings, authorized
                        )
                    test_cache = _SnapshotProjectionCache(
                        db, {'id': None, 'project_id': pid}, {}, settings, authorized
                    )
                for job in jobs:
                    job['approvals'] = _approval_history(job)
                    if job['state'] in {'failed', 'unknown'}:
                        if job.get('test') is True:
                            job['retryable'] = bool(self._payload(db, job, _cache=test_cache))
                        else:
                            mid_key = job.get('meeting_id')
                            cache = caches_by_meeting.get(mid_key) if mid_key else None
                            job['retryable'] = bool(
                                self._payload(db, job, _cache=cache)
                            ) if cache is not None else False
            return jobs

    def pending(self, principal, offset=0, *, cursor=None, db=None):
        with self.store.read_transaction() if db is None else nullcontext(db) as db:
            pid = principal['project_id']
            self.store._acl(db, principal, pid, {'owner'})
            anchor = None
            if cursor is not None:
                require(isinstance(cursor, str) and ':' in cursor and len(cursor) <= 256, '页码无效', 400)
                ts_raw, anchor_id = cursor.split(':', 1)
                try:
                    anchor_ts = float(ts_raw)
                except ValueError:
                    raise LiveError('页码无效', 400) from None
                require(math.isfinite(anchor_ts) and bool(anchor_id), '页码无效', 400)
                anchor = (anchor_ts, anchor_id)
            elif offset:
                require(isinstance(offset, int) and offset >= 0, '页码无效', 400)
                boundary = db.execute(
                    """SELECT coalesce(json_extract(data,'$.created_at'), 0), id
                       FROM records
                       WHERE kind='wb_feishu_job'
                         AND json_extract(data,'$.project_id')=?
                         AND json_extract(data,'$.state')='awaiting'
                       ORDER BY coalesce(json_extract(data,'$.created_at'), 0) DESC, id ASC
                       LIMIT 1 OFFSET ?""",
                    (pid, offset - 1),
                ).fetchone()
                if boundary is None:
                    return dict(items=[], more=False, next_cursor=None)
                anchor = (float(boundary[0]), boundary[1])
            if anchor is None:
                rows = db.execute(
                    """SELECT id, json_extract(data,'$.title'), coalesce(json_extract(data,'$.created_at'), 0)
                       FROM records
                       WHERE kind='wb_feishu_job'
                         AND json_extract(data,'$.project_id')=?
                         AND json_extract(data,'$.state')='awaiting'
                       ORDER BY coalesce(json_extract(data,'$.created_at'), 0) DESC, id ASC
                       LIMIT 21""",
                    (pid,),
                ).fetchall()
            else:
                anchor_ts, anchor_id = anchor
                rows = db.execute(
                    """SELECT id, json_extract(data,'$.title'), coalesce(json_extract(data,'$.created_at'), 0)
                       FROM records
                       WHERE kind='wb_feishu_job'
                         AND json_extract(data,'$.project_id')=?
                         AND json_extract(data,'$.state')='awaiting'
                         AND (coalesce(json_extract(data,'$.created_at'), 0) < ?
                              OR (coalesce(json_extract(data,'$.created_at'), 0) = ? AND id > ?))
                       ORDER BY coalesce(json_extract(data,'$.created_at'), 0) DESC, id ASC
                       LIMIT 21""",
                    (pid, anchor_ts, anchor_ts, anchor_id),
                ).fetchall()
            more = len(rows) > 20
            next_cursor = f"{float(rows[19][2])!r}:{rows[19][0]}" if more else None
            return dict(
                items=[dict(id=row[0], title=row[1]) for row in rows[:20]],
                more=more,
                next_cursor=next_cursor,
            )

    def _payload(self, db, job, *, preview=False, _cache=None):
        pid = job['project_id']
        if _cache is not None and pid == _cache.meeting['project_id']:
            settings = _cache.settings
            authorized = _cache.authorized
            target_hash = _cache.target_hash
        else:
            settings = _settings(db, pid)
            authorized = bool(_authorized(db, settings, pid))
            target_hash = digest(encode(settings))
        if (job.get('delivery_version') != DELIVERY_VERSION or not authorized
                or settings['revision'] != job.get('revision')
                or target_hash != job.get('target_hash')):
            return None
        if job.get('stage') not in ('document', 'message') or job.get('message_id'):
            return None
        if job['stage'] == 'document' and (job.get('remote_id') or job.get('url') or job.get('receipt_hash')):
            return None
        if job.get('test') is True:
            payload = settings, TEST_TITLE, TEST_BODY, '合成查证结果已生成。'
        else:
            payload = self._card_payload(db, settings, job, preview, _cache=_cache)
        if not payload:
            return None
        if job['stage'] == 'message':
            remote_id, url = job.get('remote_id'), job.get('url')
            if not settings.get('chat_id') or not _valid_document(remote_id, url):
                return None
            if job.get('notification_only'):
                if (job.get('mode') != 'review' or not job.get('receipt_hash')
                        or job.get('notification_hash') != _notification_hash(job, settings, payload[1], payload[3])):
                    return None
            elif job.get('receipt_hash') != _receipt_hash(job, payload, remote_id, url):
                return None
        return payload

    def _card_payload(self, db, settings, job, preview, *, _cache=None):
        pid = job['project_id']
        doc_id = job.get('doc_id')
        if not doc_id:
            return None
        if _cache is not None and job.get('meeting_id') == _cache.meeting['id']:
            doc, doc_hash_ok = _cache.document(doc_id)
            question = _cache.questions_by_id.get(job.get('question_id'))
            meeting = _cache.meeting
        else:
            doc = _row(db, 'wb_document', doc_id)
            doc_hash_ok = bool(doc and isinstance(doc.get('content'), str) and digest(doc['content']) == doc.get('hash'))
            question = _row(db, 'wb_question', job.get('question_id'))
            meeting = _row(db, 'wb_meeting', job.get('meeting_id'))
        if (not doc or not meeting or not question or meeting['state'] not in {'active', 'ended'}
                or (meeting['id'], question['id'], doc['id']) != (job.get('meeting_id'), job.get('question_id'), doc_id)
                or meeting['project_id'] != pid or question.get('project_id') != pid
                or question.get('meeting_id') != meeting['id'] or doc.get('meeting_id') != meeting['id']
                or doc.get('question_id') != question['id'] or question.get('artifact_id') != doc['id']
                or question['state'] not in {'completed', 'insufficient'} or doc['state'] != 'saved'
                or question['version'] != job.get('version') or doc.get('question_version') != job.get('version')
                or question['generation'] != job.get('generation') or doc.get('question_generation') != job.get('generation')
                or doc.get('meeting_generation') != job.get('meeting_generation')
                # Normal meeting end bumps generation once, without changing existing saved answers.
                or meeting.get('generation') != job.get('meeting_generation', 0) + int(
                    job.get('meeting_state') == 'active' and meeting['state'] == 'ended')
                or digest(encode(meeting.get('permissions'))) != job.get('permissions_hash')
                or question.get('basis_stale') or doc.get('basis_stale') or doc.get('hash') != job.get('doc_hash')
                or not doc_hash_ok or not question.get('result')
                or question['title'] != job.get('title') or _result_signature(question) != job.get('signature')
                or not job.get('basis_hash') or _basis_hash(db, meeting, question, _cache=_cache) != job.get('basis_hash')
                or not self._shareable(db, meeting, question, _cache=_cache)):
            return None
        if job.get('mode') == 'auto':
            if not _automatic(question) or digest(meeting['title']) != job.get('meeting_title_hash'):
                return None
        elif job.get('mode') != 'review':
            return None
        answer = ((question.get('result') or {}).get('brief') or {}).get('short_answer', '')
        if question['state'] == 'insufficient':
            answer = '依据不足。' + answer
        title, body = f"{meeting['title']} · {job['title']}", doc['content']
        previous = db.execute("""SELECT json_extract(data,'$.url'), json_extract(data,'$.remote_id')
                    FROM records WHERE kind='wb_feishu_job'
                    AND json_extract(data,'$.question_id')=? AND json_extract(data,'$.revision')=?
                    AND json_extract(data,'$.target_hash')=?
                    AND json_extract(data,'$.created_at')<? AND json_extract(data,'$.url')!=''
                    ORDER BY json_extract(data,'$.created_at') DESC LIMIT 1""",
                    (job['question_id'], job['revision'], job['target_hash'], job['created_at'])).fetchone()
        if previous and _valid_document(previous[1], previous[0]):
            title = '修订版 · ' + title
            body += f"\n\n[查看上一版飞书文档]({previous[0]})\n"
        payload = settings, title, body, answer[:300]
        if job['mode'] == 'review' and not preview:
            if (not job.get('challenge') or job.get('confirmed_by') != settings['authorized_by']
                    or job.get('confirmation') != self._fingerprint(job, payload, meeting)):
                return None
        return payload

    @staticmethod
    def _fingerprint(job, payload, meeting):
        # Include the actual title, notification and prior revision link, not just the result signature.
        binding = {k: job[k] for k in ('id', 'project_id', 'meeting_id', 'question_id', 'version',
                                        'generation', 'doc_id', 'doc_hash', 'signature', 'permissions_hash',
                                        'delivery_version', 'basis_hash')}
        if job.get('notification_only'):
            binding['notification_hash'] = job['notification_hash']
        return digest(encode([binding, job.get('challenge'), job['meeting_generation'], meeting.get('renamed_at'), payload]))

    def review(self, principal, job_id, *, confirmation=None, dismiss=False):
        with self.store.transaction() as db:
            pid = principal['project_id']
            self.store._acl(db, principal, pid, {'owner'})
            job = self.store._get(db, JOB, job_id)
            require(job['project_id'] == pid, '找不到此任务', 404)
            require(job.get('mode') == 'review' and job['state'] == 'awaiting', '此任务已处理，请刷新', 409)
            if dismiss:
                job.update(state='cancelled', updated_at=time.time(), error='仅保留在本机')
            else:
                payload = self._payload(db, job, preview=True)
                require(payload, '文档、权限或目标已变更，不能发送。可选择仅留本机。', 409)
                settings, title, body, answer = payload
                require(settings['authorized_by'] == principal['id'], '请由保存飞书设置的主持人确认', 403)
                meeting = _row(db, 'wb_meeting', job['meeting_id'])
                if confirmation is None:
                    job['challenge'] = secrets.token_hex(16)
                    self.store._put(db, JOB, job_id, job)
                    link = job['url'] if job.get('notification_only') else '【新建文档链接】'
                    return dict(fingerprint=self._fingerprint(job, payload, meeting), title=_safe_text(title, 230),
                                body='已有云文档，仅补发下方群通知。' if job.get('notification_only') else _plain_markdown(body),
                                message=f"{title}\n{answer}\n{link}" if settings['chat_id'] else '',
                                account=settings['account_name'], folder=settings['folder_name'],
                                folder_token=settings['folder_token'], chat=settings['chat_name'], chat_id=settings['chat_id'])
                fingerprint = self._fingerprint(job, payload, meeting)
                require(job.get('challenge') and confirmation == fingerprint, '预览已过期，请重新核对', 409)
                when = time.time()
                job['approvals'] = [*_approval_history(job),
                                    _approval(job, 'manual', job['stage'], principal['id'], when, fingerprint)]
                job.update(state='queued', confirmed_by=principal['id'], confirmation=fingerprint,
                           confirmed_at=when, updated_at=when)
            self.store._put(db, JOB, job_id, job)
        if not dismiss:
            self._notify()

    def retry(self, principal, job_id, *, confirm_unknown=False):
        with self.store.transaction() as db:
            self.store._acl(db, principal, principal['project_id'], {'owner'})
            job = self.store._get(db, JOB, job_id)
            require(job['project_id'] == principal['project_id'], '找不到此任务', 404)
            require(job['state'] in {'failed', 'unknown'}, '该任务无需重试', 409)
            require(job['state'] != 'unknown' or confirm_unknown is True, '上次发送结果未知，请先到飞书核对并确认重试', 409)
            require(_settings(db, principal['project_id']).get('authorized_by') == principal['id'],
                    '请由保存飞书设置的主持人确认', 403)
            require(self._payload(db, job), '设置或文档已变更，此任务不能重新发送', 409)
            job['approvals'] = [*_approval_history(job),
                                _approval(job, 'retry', job['stage'], principal['id'], time.time(), job.get('confirmation'))]
            job.update(state='queued', error='', updated_at=time.time())
            self.store._put(db, JOB, job['id'], job)
        self._notify()
        return job

    def _claim(self):
        # The idle poll uses a read connection and cannot wait behind a recording writer.
        query = """SELECT id FROM (
                       SELECT id, updated_at FROM (
                           SELECT id, json_extract(data,'$.updated_at') AS updated_at
                           FROM records INDEXED BY wb_feishu_dispatch
                           WHERE kind='wb_feishu_job' AND json_extract(data,'$.state')='queued'
                           ORDER BY json_extract(data,'$.updated_at'), id LIMIT 1
                       )
                       UNION ALL
                       SELECT id, updated_at FROM (
                           SELECT id, json_extract(data,'$.updated_at') AS updated_at
                           FROM records INDEXED BY wb_feishu_dispatch
                           WHERE kind='wb_feishu_job' AND json_extract(data,'$.state')='running'
                             AND json_extract(data,'$.updated_at')<?
                           ORDER BY json_extract(data,'$.updated_at'), id LIMIT 1
                       )
                   ) ORDER BY updated_at, id LIMIT 1"""
        cutoff = time.time() - 600  # Longer than the bounded CLI call and auth preflight combined.
        with self.store.read_transaction() as db:
            if not db.execute(query, (cutoff,)).fetchone():
                return None
        with self.store.transaction() as db:
            row = db.execute(query, (cutoff,)).fetchone()
            if not row:
                return None
            job = self.store._get(db, JOB, row[0])
            if job['state'] == 'running':
                job.update(state='unknown', error='上次发送中断，请先到飞书核对')
            elif not self._payload(db, job):
                job.update(state='cancelled', error='外发授权、目标或文档版本已失效')
            else:
                job.update(state='running', lease=uid('send'), handoff=False)
            job['updated_at'] = time.time()
            self.store._put(db, JOB, job['id'], job)
            return job

    def _checked_payload(self, job):
        # Neither CLI calls nor account changes controlled by other processes
        # are atomic with SQLite. Re-read authorization *after* target checks.
        with self.store.read_transaction() as db:
            settings = _settings(db, job['project_id'])
        if digest(encode(settings)) != job['target_hash']:
            return None
        account = self.cli.status(verify=True)
        require(account.get('connected') and account.get('account_key') == settings['account_key'],
                '飞书账号未授权或账号已变更，请重新连接原账号', 409)
        folder = self.cli.validate_folder(settings['folder_token'])
        if folder.get('token') != settings['folder_token'] or folder.get('name') != settings['folder_name']:
            return None
        if settings['chat_id']:
            chat = self.cli.validate_chat(settings['chat_id'])
            if chat.get('id') != settings['chat_id'] or chat.get('name') != settings['chat_name']:
                return None
        # Commit the handoff marker under the same write fence as deletion.
        # After this point an authorized call may complete even if local data is deleted.
        with self.store.transaction() as db:
            current = _row(db, JOB, job['id'])
            if current != job:
                return None
            payload = self._payload(db, current)
            if payload:
                current['handoff'] = True
                self.store._put(db, JOB, job['id'], current)
            return payload

    def process_one(self):
        if time.monotonic() >= self.next_expiry_check:
            with self.store.transaction() as db:
                expire(db)
            self.next_expiry_check = time.monotonic() + 3600
        job = self._claim()
        if not job:
            return False
        if job['state'] != 'running':
            return True
        dispatched = False
        update = {}
        try:
            with self._pin_account():
                payload = self._checked_payload(job)
                if not payload:
                    update = dict(state='cancelled', error='发送前授权、目标或文档已变更')
                else:
                    settings, title, body, answer = payload
                    if job['stage'] == 'document':
                        dispatched = True
                        receipt = self.cli.create_document(settings['folder_token'], title, body)
                        remote_id, url = receipt.get('document_id'), receipt.get('url')
                        require(_valid_document(remote_id, url), '文档回执无法核实，请先到飞书核对', 409)
                        update = dict(state='queued' if settings['chat_id'] else 'sent',
                                      stage='message' if settings['chat_id'] else 'document',
                                      url=url, remote_id=remote_id,
                                      receipt_hash=_receipt_hash(job, payload, remote_id, url))
                        if settings['chat_id'] and not job.get('test'):
                            update['notification_hash'] = _notification_hash({**job, **update}, settings, title, answer)
                    else:
                        dispatched = True
                        receipt = self.cli.send_message(settings['chat_id'], f"{title}\n{answer}\n{job['url']}", job['id'])
                        mid = receipt.get('message_id')
                        require(isinstance(mid, str) and mid.startswith('om_') and len(mid) > 3,
                                '群通知回执无法核实，请先到飞书核对', 409)
                        update = dict(state='sent', message_id=mid)
        except LiveError as exc:
            unknown = dispatched and getattr(exc, 'uncertain', True)
            update = dict(state='unknown' if unknown else 'failed', error=str(exc)[:500])
        except Exception:
            update = dict(state='unknown' if dispatched else 'failed', error='未收到可核验的飞书回执，请检查连接和目标')
        with self.store.transaction() as db:
            current = _row(db, JOB, job['id'])
            if current is None:
                finish_detached(db, job, update)
            elif current['state'] in {'running', 'unknown'} and current.get('lease') == job['lease']:
                was_unknown = current['state'] == 'unknown'
                current.update(**update, updated_at=time.time())
                if was_unknown and current['state'] == 'queued':
                    current.update(state='cancelled', error='已补记文档回执，通知已停止')
                if current['state'] == 'queued' and not self._payload(db, current):
                    current.update(state='cancelled', error='文档已发送，通知前设置或文档已变更')
                current.pop('lease', None)
                current.pop('handoff', None)
                self.store._put(db, JOB, job['id'], current)
        return True
