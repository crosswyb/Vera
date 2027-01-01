"""Local meeting deliverables, independent of question detection and search."""

import bisect
import hashlib
import heapq
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from pathlib import Path
from datetime import datetime
from difflib import SequenceMatcher

from live.artifact_writer import digest
from live.meeting_references import has_local_material
from live.recording_archive import RecordingArchive, identity, logical_track_duration
from live.speech_settings import LOCAL_SPEECH_PROVIDERS
from live.transcript_reading_archive import (
    IMPORT_ARCHIVE_DEBOUNCE_SECONDS,
    StageBusy, TranscriptReadingArchive, archive_slot, prepare_file, public_reading, reading_source_signature,
)
from live.store import LiveError, WB_MEETING_SUMMARY_ACTIVE_WHERE, database_files_signature, encode, match_if_none_match, require, uid
from live import summary_revision_export as rev_export
from live.workbench_contracts import MeetingSummary, SUMMARY_SECTIONS


SOURCE_LABELS = {"system": "电脑声音", "microphone": "麦克风", "file": "导入音频"}
SUMMARY_REVISION_RECORD = "wb_summary_memory_revision"
_SUMMARY_REVISION_LIMIT = 40
_VERIFICATION_METHOD = re.compile(r"核对|核验|校验|验证|检查|比对|对照|查阅|复核|\b(?:verify|compare|inspect|check)\b", re.I)
_BLEED_NONWORD_RE = re.compile(r'[^\w]+')
_BLEED_QUALIFIER_RE = re.compile(r'[a-z0-9]+|没有|未|不|无|可|只|仅|除外')


class SummaryValidationError(LiveError, ValueError):
    """A summary contract error that can be corrected before publication."""


def _summary_require(condition, message, code):
    if not condition:
        raise SummaryValidationError(message, 409, code=code)


def distinct_utterances(segments):
    """Filter likely speaker bleed in model input while keeping all archived originals."""
    kept = {}
    # Per (epoch, source): [active_min_heap, floor, expired_ends, expired_items]
    # active_min_heap entries: (end, seq_idx, start, text, text_len, qualifiers)
    # expired_items is maintained sorted by end ascending so out-of-order segments
    # can binary-search only entries with end > start while in-order segments only
    # scan the small currently-active min-heap.
    tracks = {}
    seq_idx = 0
    for segment in sorted(segments, key=lambda s: s.get('event_seq', 0)):
        source = segment.get('source')
        epoch = segment.get('capture_epoch')
        start, end = segment.get('audio_start_ms'), segment.get('audio_end_ms')
        duplicate = False
        if source in {'microphone', 'system'} and epoch and start is not None and end is not None and end > start:
            raw = segment['text'].lower()
            text = _BLEED_NONWORD_RE.sub('', raw)
            text_len = len(text)
            if text_len >= 12:
                qualifiers = _BLEED_QUALIFIER_RE.findall(raw)
                other_source = 'system' if source == 'microphone' else 'microphone'
                dur = end - start
                other_state = tracks.get((epoch, other_source))
                if other_state is not None:
                    active, floor, expired_ends, expired_items = other_state
                    if start >= floor:
                        while active and active[0][0] <= start:
                            popped = heapq.heappop(active)
                            p_end = popped[0]
                            if not expired_ends or p_end >= expired_ends[-1]:
                                expired_ends.append(p_end)
                                expired_items.append(popped)
                            else:
                                pos = bisect.bisect_right(expired_ends, p_end)
                                expired_ends.insert(pos, p_end)
                                expired_items.insert(pos, popped)
                        other_state[1] = start
                        candidates = active
                    else:
                        pos = bisect.bisect_right(expired_ends, start)
                        candidates = (*active, *expired_items[pos:]) if pos < len(expired_items) else active
                    for other_end, _oidx, other_start, other_text, other_len, other_qualifiers in candidates:
                        if other_start >= end:
                            continue
                        overlap = (end if end < other_end else other_end) - (start if start > other_start else other_start)
                        other_dur = other_end - other_start
                        if overlap < .65 * (dur if dur < other_dur else other_dur):
                            continue
                        if qualifiers != other_qualifiers:
                            continue
                        min_len = text_len if text_len < other_len else other_len
                        if 2 * min_len < .88 * (text_len + other_len):
                            continue
                        if SequenceMatcher(None, text, other_text, autojunk=False).ratio() >= .88:
                            duplicate = True
                            break
                if not duplicate:
                    own_state = tracks.get((epoch, source))
                    if own_state is None:
                        own_state = [[], 0, [], []]
                        tracks[(epoch, source)] = own_state
                    seq_idx += 1
                    entry = (end, seq_idx, start, text, text_len, qualifiers)
                    if end > own_state[1]:
                        heapq.heappush(own_state[0], entry)
                    else:
                        exp_ends, exp_items = own_state[2], own_state[3]
                        pos = bisect.bisect_right(exp_ends, end)
                        exp_ends.insert(pos, end)
                        exp_items.insert(pos, entry)
        if not duplicate:
            kept[segment['id']] = segment
    return [s for s in segments if s['id'] in kept]


def final_segments(workbench, db, meeting, *, include_disputed=False):
    recordings = {r["id"]: r for r in meeting.get("recordings", [])}
    mid = meeting["id"]
    rows = db.execute("""SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?
        AND json_extract(data,'$.type')='transcript.final'
        AND (? OR NOT coalesce(json_extract(data,'$.transcript_disputed'),0))""",
        (mid + ":", mid + ";", include_disputed))
    segments = [json.loads(row[0]) for row in rows]
    def position(s):
        recording = recordings.get(s["capture_epoch"] + ":" + s["source"], {})
        return (recording.get("started_at", s["received_at"]) + s.get("audio_start_ms", 0) / 1000,
                s.get("event_seq", 0)) if s["source"] != "file" else (s.get("audio_start_ms", 0) / 1000, s.get("event_seq", 0))
    return sorted(segments, key=position)


def transcript_fingerprint(segments):
    return digest(json.dumps([(s["id"], s["revision"], s["text"]) for s in segments], ensure_ascii=False))


def clock(ms):
    seconds = int(ms or 0) // 1000
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def transcript_anchor(segment_id, revision):
    """Return a stable, renderer-safe anchor for one transcript revision."""
    return "transcript-" + digest(f"{segment_id}:{revision}")[:16]


def requires_expanded_overview(segments):
    """Require the expanded overview when there is enough transcript to summarize."""
    return len(segments) >= 3 and sum(len(str(s.get("text", ""))) for s in segments) >= 240


def render_transcript(meeting, segments):
    lines = ["# " + meeting["title"] + " · 全量转录", "", "> 语音识别结果可能有误，请结合原始音频核对。撤回内容不计入正文。", "",
             f"- 有效最终片段：{len(segments)}", f"- 会议 ID：{meeting['id']}", ""]
    job = meeting.get("audio_import", {})
    if job:
        lines += ["音频：" + job["file_name"], "", "导入状态：" + job["state"], ""]
    if not segments:
        lines += ["本场没有已确认的转录文字。请检查录音与识别状态；此文件不代表识别成功。", ""]
    epoch_order = []
    epoch_durations = {}
    for rec in meeting.get("recordings", ()):
        if rec.get("source") == "file" or not rec.get("epoch"):
            continue
        ep = rec["epoch"]
        if ep not in epoch_durations:
            epoch_order.append(ep)
            epoch_durations[ep] = 0
        if rec.get("state") != "missing":
            epoch_durations[ep] = max(epoch_durations[ep], logical_track_duration(meeting, rec))
    for s in segments:
        ep = s.get("capture_epoch")
        if not ep or ep == "manual" or s.get("source") == "file":
            continue
        if ep not in epoch_durations:
            epoch_order.append(ep)
            epoch_durations[ep] = 0
    for ep in epoch_order:
        if epoch_durations[ep] <= 0:
            epoch_durations[ep] = max(
                (int(s.get("audio_end_ms") or s.get("audio_start_ms") or 0)
                 for s in segments if s.get("capture_epoch") == ep and s.get("source") != "file"),
                default=0,
            )
    epoch_offsets = {}
    running_offset_ms = 0
    for ep in epoch_order:
        epoch_offsets[ep] = running_offset_ms
        running_offset_ms += epoch_durations[ep]
    for index, s in enumerate(segments, 1):
        source = "文字补充" if s["capture_epoch"] == "manual" else SOURCE_LABELS[s["source"]]
        service = {"apple_local": "Apple 中文识别", "qwen_local": "Qwen3-ASR 本机精转", "dashscope": "阿里云百炼", "deepseek": "DeepSeek 官方 ASR"}
        label = service.get(s.get("provider"), "Apple 中文识别") if s["capture_epoch"] != "manual" else "手动"
        seg_offset_ms = 0 if (s["capture_epoch"] == "manual" or s.get("source") == "file") else epoch_offsets.get(s["capture_epoch"], 0)
        lines += [f"<a id=\"{transcript_anchor(s['id'], s['revision'])}\"></a>",
                  f"## S{index:04d} · {clock((s.get('audio_start_ms') or 0) + seg_offset_ms)} · {source}", "",
                  f"录音段：{s['capture_epoch']} · 识别服务：{label} · 识别时间：{s.get('occurred_at', '')}", ""]
        if s.get("transcript_disputed"):
            lines += ["> 此处转写有分歧，请核对原音。", ""]
        lines += [s["text"], ""]
    return "\n".join(lines)


def _summary_point_anchor(section, point):
    refs = sorted({(ref["segment_id"], ref["revision"]) for ref in point["source_refs"]})
    return "minutes-" + digest(encode([section, point["text"], refs]))[:24]


def render_summary(meeting, segments, result=None, status="local_only", *, overview_needs_review=False,
                   presentation=None, revisions=None):
    lines = ["# " + meeting["title"] + " · 会议纪要", "", "> 根据会议转录整理，供参会者核对；不替代正式确认。", "",
             "- 会议日期：" + datetime.fromtimestamp(meeting["created_at"]).astimezone().strftime("%Y-%m-%d %H:%M"), ""]
    if result is not None:
        lines += ["## 会议概述", ""]
        if overview_needs_review:
            lines += ["> 概述待完善，可在应用中单独补写。", ""]
        if overview := result.get("overview", "").strip():
            lines += [overview, ""]
        presentation = presentation or {}
        sections = {"topics": "讨论要点", "decisions": "明确决定", "actions": "后续行动", "open_questions": "未决问题"}
        order = ("decisions", "actions", "topics", "open_questions") if presentation.get("order") == "decision_first" else SUMMARY_SECTIONS
        for key in order:
            title = sections[key]
            lines += ["## " + title, ""]
            items = result.get(key, [])
            if items:
                rendered_items = [
                    revisions[_summary_point_anchor(key, item)]
                    if revisions and item.get("source_refs") and _summary_point_anchor(key, item) in revisions
                    else item["text"]
                    for item in items
                ]
                if presentation.get("format") == "paragraphs":
                    lines.append("\n\n".join(rendered_items))
                else:
                    lines.extend("- " + text for text in rendered_items)
            else:
                lines += ["转录中未提取到明确内容。"]
            lines += [""]
    else:
        statuses = {"pending": "AI 总结正在等待生成。",
                    "running": "AI 总结正在生成。",
                    "cancelled": "已停止本次纪要生成。已发出的请求仍可能计费。",
                    "failed": "AI 总结生成失败，可在应用中重试。",
                    "outcome_unknown": "本次生成结果未确认，已停止继续尝试。如手动重新生成，会再次请求模型，可能重复计费。",
                    "local_only": "本场未启用 AI 总结。",
                    "permission_revoked": "本场模型授权已关闭，已停止后续总结请求。"}
        if meeting["state"] == "active" and meeting.get("permissions", {}).get("model"):
            statuses["local_only"] = "会议尚未结束，结束后将整理 AI 总结。"
        if (meeting.get("summary") or {}).get("minutes_v2_requested"):
            # Status files are immutable snapshots. An old file must not say
            # "still waiting" forever after the document has been delivered.
            statuses.update(pending="请在 Vera 查看整理进度和最新纪要。",
                            running="请在 Vera 查看整理进度和最新纪要。",
                            completed="请在 Vera 查看最新纪要。")
        lines += [statuses.get(status, statuses["local_only"]), ""]
        if not segments:
            lines += ["没有已确认的转录内容，请检查录音和识别状态。", ""]
    return "\n".join(lines)


def overview_needs_review(overview, segments):
    length = len(re.sub(r"\s+", "", overview))
    return length == 0 or (requires_expanded_overview(segments) and not 120 <= length <= 360)


def validate_overview(overview, segments):
    _summary_require(not overview_needs_review(overview, segments), "会议概述为空或篇幅不符合要求", "overview_length")
    return overview


def validate_summary(result, segments):
    result = MeetingSummary.model_validate(result).model_dump()
    visible = {(s["id"], s["revision"]): s["text"] for s in segments}
    for key in SUMMARY_SECTIONS:
        for item in result[key]:
            for ref in item["source_refs"]:
                identity = (ref["segment_id"], ref["revision"])
                _summary_require(identity in visible, "纪要依据不在本次转录中", "source_ref_not_in_transcript")
                if ref["quote"]:
                    _summary_require(ref["quote"] in visible[identity],
                                     "纪要引文与转录不一致", "summary_quote_not_in_transcript")
                else:
                    del ref["quote"]  # Preserve the archived shape of older results.
    return result


def _summary_refs_current(refs, segments):
    return isinstance(refs, (list, tuple)) and bool(refs) and all(
        isinstance(ref, dict)
        and isinstance(ref.get("segment_id"), str)
        and (segment := segments.get(ref["segment_id"])) is not None
        and segment["revision"] == ref.get("revision")
        and (ref.get("quote") is None or (isinstance(ref["quote"], str) and ref["quote"] in segment["text"]))
        for ref in refs
    )


def _current_summary(meeting, segments):
    summary = meeting.get("summary", {})
    result = summary.get("result")
    if not result or summary.get("basis_stale") or summary.get("fingerprint") != transcript_fingerprint(segments):
        return None, {}
    return digest(encode([summary["fingerprint"], result])), result


_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_BACKEND_REV_RE = re.compile(r"[0-9a-f]{40}(?:-dirty)?")
_SUMMARY_REQUEST_PHASES = {"extract", "review", "audit", "threads", "overview"}
MAX_SUMMARY_TERM_CORRECTIONS = 12
_TRANSCRIPT_BASIS_CACHE_MAXSIZE = 64


class _TranscriptBasisCache:
    """Thread-safe bounded LRU cache for verified transcript fingerprints & V2 digests."""

    def __init__(self, maxsize=_TRANSCRIPT_BASIS_CACHE_MAXSIZE):
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._entries = OrderedDict()

    def get(self, key):
        with self._lock:
            if key not in self._entries:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def put(self, key, value):
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self):
        with self._lock:
            self._entries.clear()


def _store_transcript_basis_cache(store):
    cache = getattr(store, "_transcript_basis_cache", None)
    if cache is not None:
        return cache
    cache = _TranscriptBasisCache()
    try:
        store._transcript_basis_cache = cache
    except (AttributeError, TypeError):
        return None
    return cache


def _bounded_term_diff_pair(from_title, confirmed_title, limit=120):
    """Preserve the differing term and surrounding context within `limit` code points."""
    src = (from_title or "").strip()
    dst = (confirmed_title or "").strip()
    if not src or not dst or src == dst:
        return None
    if len(src) <= limit and len(dst) <= limit:
        return src, dst
    min_len = min(len(src), len(dst))
    prefix = 0
    while prefix < min_len and src[prefix] == dst[prefix]:
        prefix += 1
    max_suffix = min_len - prefix
    suffix = 0
    while suffix < max_suffix and src[len(src) - 1 - suffix] == dst[len(dst) - 1 - suffix]:
        suffix += 1
    src_end = len(src) - suffix
    dst_end = len(dst) - suffix

    def _window(text, diff_start, diff_end):
        if len(text) <= limit:
            return text
        diff_len = diff_end - diff_start
        if diff_len >= limit:
            lead = "…" if diff_start > 0 else ""
            tail = "…" if diff_start + limit - len(lead) < len(text) else ""
            budget = limit - len(lead) - len(tail)
            return lead + text[diff_start:diff_start + budget] + tail
        spare = limit - diff_len
        ctx_left = min(diff_start, spare // 2)
        ctx_right = min(len(text) - diff_end, spare - ctx_left)
        ctx_left = min(diff_start, spare - ctx_right)
        start = diff_start - ctx_left
        end = diff_end + ctx_right
        need_left = start > 0
        need_right = end < len(text)
        trim = int(need_left) + int(need_right)
        if trim:
            trim_left = min(ctx_left, trim)
            start += trim_left
            trim -= trim_left
            if trim:
                trim_right = min(ctx_right, trim)
                end -= trim_right
                trim -= trim_right
            if trim:
                end -= trim
        return ("…" if need_left else "") + text[start:end] + ("…" if need_right else "")

    bounded_src = _window(src, prefix, src_end)
    bounded_dst = _window(dst, prefix, dst_end)
    if not bounded_src or not bounded_dst or bounded_src == bounded_dst:
        return None
    return bounded_src[:limit], bounded_dst[:limit]


def _resolve_git_revision(repo_root):
    try:
        dot_git = Path(repo_root) / ".git"
        if dot_git.is_symlink():
            return "未知"
        if dot_git.is_file():
            first_line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
            if not first_line.startswith("gitdir:"):
                return "未知"
            git_dir = (dot_git.parent / first_line[7:].strip()).resolve()
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file() and not commondir_file.is_symlink():
                common_rel = commondir_file.read_text(encoding="utf-8").strip()
                common_dir = (git_dir / common_rel).resolve() if common_rel else git_dir
            else:
                common_dir = git_dir
        elif dot_git.is_dir():
            git_dir = common_dir = dot_git.resolve()
        else:
            return "未知"
        head_file = git_dir / "HEAD"
        if not head_file.is_file() or head_file.is_symlink():
            return "未知"
        head = head_file.read_text(encoding="utf-8").strip()
        if _GIT_SHA_RE.fullmatch(head):
            return head
        if not head.startswith("ref:"):
            return "未知"
        ref_rel = head[4:].strip()
        ref_parts = Path(ref_rel).parts
        if not ref_rel.startswith("refs/") or ".." in ref_parts:
            return "未知"
        for base in (git_dir, common_dir):
            ref_path = base / ref_rel
            if ref_path.is_file() and not ref_path.is_symlink():
                candidate = ref_path.read_text(encoding="utf-8").strip()
                if _GIT_SHA_RE.fullmatch(candidate):
                    return candidate
        packed = common_dir / "packed-refs"
        if packed.is_file() and not packed.is_symlink():
            for raw_line in packed.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[1] == ref_rel and _GIT_SHA_RE.fullmatch(parts[0]):
                    return parts[0]
    except (OSError, UnicodeError, IndexError, ValueError):
        return "未知"
    return "未知"


def _backend_revision(*, frozen=None, repo_root=None, bundle_root=None):
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        if bundle_root is not None:
            roots = (Path(bundle_root),)
        else:
            meipass = getattr(sys, "_MEIPASS", None)
            exe_dir = Path(sys.executable).resolve().parent
            roots = (Path(meipass), exe_dir) if meipass else (exe_dir,)
        for base in roots:
            manifest = base / "BACKEND_REVISION"
            try:
                if manifest.is_file() and not manifest.is_symlink():
                    candidate = manifest.read_text(encoding="utf-8").strip()
                    if _BACKEND_REV_RE.fullmatch(candidate):
                        return candidate
            except (OSError, UnicodeError):
                continue
        return "未知"
    source_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    return _resolve_git_revision(source_root)


def runtime_identity(*, include_backend=False):
    # DesktopHost supplies only fields from the running bundle, never the checkout.
    def field(key, pattern):
        value = os.environ.get("VERA_RUNTIME_" + key, "")
        return value if re.fullmatch(pattern, value) else "unknown"

    identity = {"version": field("CFBundleShortVersionString", r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}"),
                "build": field("CFBundleVersion", r"[0-9]{1,10}"),
                "source": field("ZSJHSourceRevision", r"[0-9a-f]{40}")}
    if include_backend:
        frozen = bool(getattr(sys, "frozen", False))
        identity["backend_mode"] = "frozen" if frozen else "source"
        identity["backend_revision"] = _backend_revision(frozen=frozen)
    return identity


_END_GRANT_HEX = re.compile(r"[0-9a-f]{64}")


def _write_end_grant(meeting, value):
    reading = meeting.get("transcript_reading")
    if isinstance(reading, dict):
        meeting.pop("end_grant", None)
        reading["end_grant"] = value
    else:
        meeting["end_grant"] = value


def _inspect_end_grant(meeting):
    reading = meeting.get("transcript_reading")
    has_top = "end_grant" in meeting
    has_nested = isinstance(reading, dict) and "end_grant" in reading
    if has_top and has_nested:
        return "invalid", "both", None
    if not has_top and not has_nested:
        return "missing", None, None
    loc = "reading" if has_nested else "top"
    val = reading["end_grant"] if has_nested else meeting["end_grant"]
    if val is None:
        return "none", loc, None
    if isinstance(val, str) and _END_GRANT_HEX.fullmatch(val):
        return "present", loc, val
    return "invalid", loc, None


def _has_valid_end_grant(meeting):
    state, _, val = _inspect_end_grant(meeting)
    return state == "present" and val == _grant_version(meeting)


def _consume_end_grant(meeting):
    reading = meeting.get("transcript_reading")
    if isinstance(reading, dict) and "end_grant" in reading:
        reading["end_grant"] = None
        meeting.pop("end_grant", None)
    elif "end_grant" in meeting:
        meeting["end_grant"] = None


def _revoke_unconsumed_end_grant(meeting):
    reading = meeting.get("transcript_reading")
    if isinstance(reading, dict) and "end_grant" in reading:
        if reading["end_grant"] is not None:
            reading["end_grant"] = None
        meeting.pop("end_grant", None)
    elif "end_grant" in meeting and meeting["end_grant"] is not None:
        meeting["end_grant"] = None


def _has_existing_archive_footprint(meeting):
    reading = meeting.get("transcript_reading")
    return bool(
        meeting.get("base_files")
        or meeting.get("index_path")
        or (isinstance(reading, dict) and (reading.get("original_basis") or reading.get("last_saved")))
    )


def _grant_version(meeting):
    permissions = meeting.get("permissions", {})
    fields = [meeting["id"], meeting["project_id"], meeting["data_scope"],
              meeting.get("output_root"), meeting.get("directory"),
              permissions.get("model"), permissions.get("model_recipient"),
              permissions.get("model_granted_at", permissions.get("updated_at"))]
    # Older workers must reject this queue entry even if live text was enabled.
    if "post_minutes" in meeting:
        fields.append(meeting["post_minutes"])
    return digest(encode(fields))


# Only suggest a single spelling change in a distinct term. Sentence edits,
# quantities and ambiguous repeated occurrences remain ordinary local edits.
_TERM = re.compile(r"(?<![a-zA-Z0-9_-])[A-Za-z]{4,32}(?![a-zA-Z0-9_-])|(?<=“)[\u4e00-\u9fff]{3,12}(?=”)")
_NOT_SPELLING = re.compile(r"[零〇一二三四五六七八九十百千万亿两年月日不未否无禁是增减]")


def _term_change(before, after):
    for match in _TERM.finditer(before):
        prefix, old, suffix = before[:match.start()], match.group(), before[match.end():]
        if not after.startswith(prefix) or not after.endswith(suffix):
            continue
        replacement = _TERM.match(after, len(prefix))
        if not replacement or after[replacement.end():] != suffix:
            continue
        new = replacement.group()
        if old == new or before.count(old) != 1 or new in before:
            continue
        if old.isascii():
            if not new.isascii() or not any(c.isupper() for c in old + new):
                continue
        elif _NOT_SPELLING.search(old + new):
            continue
        if len(old) == len(new):
            if sum(a != b for a, b in zip(old, new)) == 1:
                return old, new
        elif old.isascii() and abs(len(old) - len(new)) == 1:
            short, long = sorted((old, new), key=len)
            if any(long[:i] + long[i + 1:] == short for i in range(len(long))):
                return old, new
    return None


def _related_previews(meeting, version, point, revision, text, points, records, segments):
    change = _term_change(point["text"], text)
    if not change or point["section"] != "topics":
        return {}
    old, new = change
    token = re.compile(r"(?<![a-zA-Z0-9_-])" + old + r"(?![a-zA-Z0-9_-])" if old.isascii() else old)

    def evidence(item):
        # A shared segment alone is ambiguous if a name appears twice, even in separate quotes.
        sources = set()
        for ref in item["source_refs"]:
            sid = ref["segment_id"]
            count = len(token.findall(segments[sid]["text"]))
            if count > 1:
                return None
            if count and (not ref.get("quote") or token.search(ref["quote"])):
                sources.add((sid, ref["revision"]))
        return next(iter(sources)) if len(sources) == 1 else None

    source = evidence(point)
    if not source:
        return {}
    previews = {}
    for target in points:
        anchor = target["anchor"]
        prior = records.get(anchor)
        if target["section"] not in {"decisions", "actions"} or prior and not prior.get("withdrawn"):
            continue
        before = target["text"]
        if before.count(old) != 1 or new in before or not token.search(before) or source != evidence(target):
            continue
        after = before.replace(old, new)
        if len(after) > 1200 or re.search(r"[\x00-\x1f\x7f]", after):
            continue
        expected = prior["revision"] if prior else 0
        # Content binding, not an authorization token: re-derived under the owner ACL on every write.
        binding = [meeting["id"], meeting["summary"].get("generation"), version,
                   point["anchor"], revision, text, anchor, expected, before, after]
        previews[anchor] = {"anchor": anchor, "expected_revision": expected, "preview_id": digest(encode(binding)),
                            "section": target["section"], "before": before, "after": after}
    return previews


class MeetingArchive(RecordingArchive, TranscriptReadingArchive):
    def _summary_event(self, db, meeting, stage):
        if os.environ.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS") == "1":
            return
        summary = meeting["summary"]
        attempt = summary.get("attempt", {})
        # Allowlist only. Do not copy request IDs, exception messages, inputs or grants.
        payload = {key: attempt.get(key, "unknown") for key in (
            "trigger", "input_epoch", "dispatch", "file_state", "accepted", "model", "sources", "request_no")}
        if attempt.get("request_phase") in _SUMMARY_REQUEST_PHASES:
            payload["request_phase"] = attempt["request_phase"]
        if isinstance(attempt.get("is_correction"), bool):
            payload["is_correction"] = attempt["is_correction"]
        if stage in {"failed", "outcome_unknown"}:
            # Keep the failure category across retries, never the provider payload.
            from live.failure_diagnostics import REASONS, SLICE_REASONS

            details = summary.get("error_details")
            if not isinstance(details, dict):
                details = {}
            code = details.get("code") or summary.get("error")
            if isinstance(code, str) and (code in REASONS or code in {
                "http_error", "minutes_incomplete_slice", "minutes_cost_paused",
                "minutes_scan_limit", "minutes_call_limit_insufficient", "minutes_context_limit",
                "summary_reference_changed", "permission_revoked", "context_invalid",
                "context_changed", "save_failed", "model_contract_invalid",
                "request_failed", "outcome_unknown", "generation_paused",
            }):
                payload["failure_code"] = code
            if code == "http_error" and type(details.get("http_status")) is int and 100 <= details["http_status"] <= 599:
                payload["http_status"] = details["http_status"]
            reason = details.get("error_code")
            if isinstance(reason, str) and reason in SLICE_REASONS:
                payload["failure_reason"] = reason
            phase = details.get("phase")
            if isinstance(phase, str) and phase in _SUMMARY_REQUEST_PHASES:
                payload["failure_phase"] = phase
        payload.update(stage=stage, generation=summary.get("generation"),
                       visible_generation=summary.get("visible_generation"), runtime=runtime_identity())
        self._event(db, meeting, "summary.attempt", payload)

    def _queue_summary(self, db, meeting, fingerprint, owner=None, *, grant=None):
        summary = meeting["summary"]
        summary.pop("draft_grant", None)
        if not owner and self.capabilities.get("minutes_v2"):
            summary.update(minutes_v2_requested=True, minutes_mode="draft")
        summary.update(state="pending", error=None, error_details=None, target=fingerprint,
                       latest_fingerprint=fingerprint, grant_version=_grant_version(meeting),
                       requested_by=owner or meeting.get("permissions", {}).get("actor_id"), attempt={
                           "trigger": "manual" if owner else "automatic",
                           "input_epoch": meeting.get("transcript_revision_epoch", 0),
                           "dispatch": "not_dispatched", "file_state": "not_saved",
                           "accepted": False, "request_no": 0})
        summary.pop("finished_at", None)
        if grant:
            summary["draft_grant"] = grant
            if not owner:
                summary["requested_by"] = meeting["post_minutes"]["owner"]
            if "recipient" in grant:
                summary["attempt"]["draft_recipient"] = grant["recipient"]
        self._summary_event(db, meeting, "queued")

    def _grant_current(self, db, meeting, claimed=None, *, slot_key="summary"):
        slot = meeting.get(slot_key) or {}
        if slot.get("grant_version") and slot["grant_version"] != _grant_version(meeting):
            return False
        if requester := slot.get("requested_by"):
            try:
                self.store._acl(db, {"id": requester}, meeting["project_id"], {"owner"})
            except LiveError:
                return False
        if slot_key == "summary" and "draft_grant" in slot:
            from live.minutes_scope import current
            return current(self, db, meeting, claimed)
        if self._is_meeting_local_only_active(meeting) or self._has_unapproved_local_only_segments(meeting):
            return False
        if claimed is not None and (
            self._is_meeting_local_only_active(claimed) or self._has_unapproved_local_only_segments(claimed)
        ):
            return False
        return self._summary_allowed(db, meeting, claimed)

    def _end_attempt(self, db, meeting, state, error=None, details=None):
        summary = meeting["summary"]
        summary.update(state=state, error=error, error_details=details, finished_at=time.time())
        for key in ("regenerate", "lease_id", "target", "grant_version", "requested_by", "draft_grant"):
            summary.pop(key, None)
        self._summary_event(db, meeting, state)
        self._event(db, meeting, "summary." + state, {})

    def _invalidate_summary(self, db, meeting):
        summary = meeting.get("summary", {})
        if summary.get("state") in {"pending", "running"}:
            self._end_attempt(db, meeting, "failed", "context_changed")
        if summary.get("has_result") or summary.get("result"):
            summary["basis_stale"] = True

    def _legacy_correction_in_use(self, db, meeting):
        from live.minutes_document import has_document
        from live.minutes_service import head
        return (not has_document(db, meeting) and not head(db, meeting)
                and any(not row.get("withdrawn") for row in self._summary_revisions(db, meeting["id"])))

    def _summary_revisions(self, db, mid):
        rows = db.execute("SELECT data FROM records WHERE kind=? AND id>=? AND id<? ORDER BY id",
                          (SUMMARY_REVISION_RECORD, mid + ":", mid + ";"))
        return [json.loads(row[0]) for row in rows]

    def _summary_revision(self, db, mid, anchor):
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?",
                         (SUMMARY_REVISION_RECORD, mid + ":" + anchor)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _summary_points(result, segments):
        points = {}
        for section in SUMMARY_SECTIONS:
            for point in result.get(section, ()):
                if _summary_refs_current(point["source_refs"], segments):
                    anchor = _summary_point_anchor(section, point)
                    points[anchor] = {**point, "section": section, "anchor": anchor}
        return list(points.values())

    def _active_summary_revisions(self, db, meeting, segments=None):
        records = [row for row in self._summary_revisions(db, meeting["id"])
                   if not row.get("withdrawn") and row.get("text")]
        if not records:
            return {}
        segs = segments if segments is not None else final_segments(self, db, meeting)
        current = {segment["id"]: segment for segment in segs}
        return {
            row["anchor"]: row["text"]
            for row in records
            if _summary_refs_current(row["source_refs"], current)
        }

    def _publish_summary(self, meeting, content):
        # A new attempt (even an identical result) must never adopt another
        # attempt's file, including a file left after a crash before registration.
        writer = self.writer_for(meeting)
        stem = meeting["directory"] + "/03-会议纪要"
        path = stem + ".md"
        version = 1
        while writer.path(path).exists() or path in meeting.get("base_file_paths", []):
            version += 1
            path = stem + f"-v{version}.md"
        writer.write(path, content)
        require(writer.path(path).read_bytes() == content.encode("utf-8"), "纪要落盘核对失败", 409)
        record = {"path": path, "state": "saved", "hash": digest(content), "updated_at": time.time()}
        meeting.setdefault("base_files", {})["summary"] = record
        meeting.setdefault("base_file_paths", []).append(path)
        meeting["summary"]["visible_hash"] = record["hash"]

    def _visible_summary(self, db, meeting):
        # Rendering is not authorization to learn. Point anchors include the
        # original segment revisions; never substitute a newer revision here.
        summary = meeting["summary"]
        revisions = {row["anchor"]: row["text"] for row in self._summary_revisions(db, meeting["id"])
                     if row.get("text") and not row.get("withdrawn")}
        visible = {**meeting, "title": summary.get("visible_title", meeting["title"])}
        return render_summary(visible, [], summary["result"],
                              overview_needs_review=summary.get("overview_needs_review", False),
                              presentation=summary.get("presentation"), revisions=revisions)

    def _sync_summary_file_with_revisions(self, db, meeting, *, withdraw):
        summary = meeting.get("summary", {})
        result = summary.get("result")
        if result is None:
            return
        try:
            writer = self.writer_for(meeting)
            content = self._visible_summary(db, meeting)
            wanted = digest(content)
            original = meeting["directory"] + "/03-会议纪要.md"
            if (withdraw and original in meeting.get("base_file_paths", ())
                    and writer.path(original).is_file()
                    and writer.path(original).read_bytes() == content.encode("utf-8")):
                meeting.setdefault("base_files", {})["summary"] = {"path": original, "state": "saved",
                                                    "hash": wanted, "updated_at": time.time()}
            else:
                receipt = rev_export.stage_revision(writer, meeting["directory"], content)
                self.store._put(db, rev_export.RECORD, meeting["id"], receipt)
                # Until the receipt is fulfilled the old public file is untouched.
                # Registry paths are not changed inside this correction transaction.
                base = meeting.setdefault("base_files", {}).setdefault("summary", {"path": original})
                base["state"] = "save_failed"
            summary["visible_hash"] = wanted
        except (OSError, UnicodeError, LiveError):
            raise LiveError("无法核验纪要保存结果，原稿未切换", 409) from None
        # Each changed index needs a new sequence: the artifact writer never overwrites snapshots.
        self._event(db, meeting, "summary.revised", {})
        if summary.get("state") in {"pending", "running"}:
            if summary.get("minutes_v2_requested") and self._legacy_correction_in_use(db, meeting):
                summary["minutes_v2_requested"] = False
            self._end_attempt(db, meeting, "failed", "draft_changed")
        self._save(db, meeting)

    def _complete_revision_export(self, mid):
        # Phase 1: only a committed receipt can get here. If storage lost
        # a stage, reconstruct the exact approved text, not a model request.
        try:
            with self.store.transaction() as db:
                receipt = rev_export.read_receipt(db, mid)
                if not receipt:
                    return True
                m = self._hydrate_meeting_summary(db, self.store._get(db, "wb_meeting", mid))
                if m["state"] != "ended":
                    return False
                writer = self.writer_for(m)
                if not rev_export.valid_stage(writer, m["directory"], receipt):
                    content = self._visible_summary(db, m)
                    require(digest(content) == receipt["hash"], "待写入纪要已变化，请人工核对", 409)
                    receipt = rev_export.stage_revision(writer, m["directory"], content)
                    self.store._put(db, rev_export.RECORD, mid, receipt)
            with self.store.transaction() as db:
                m = self.store._get(db, "wb_meeting", mid)
                current = rev_export.read_receipt(db, mid)
                if not current:
                    return True
                if (m["state"] != "ended" or current != receipt
                        or m["summary"].get("visible_hash") != receipt["hash"]):
                    return False
                writer = self.writer_for(m)
                relative = rev_export.publish_revision(writer, m, receipt)
                m["base_files"]["summary"] = {"path": relative, "hash": receipt["hash"],
                                             "updated_at": time.time(), "state": "saved"}
                m.setdefault("base_file_paths", []).append(relative)
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (rev_export.RECORD, mid))
                self._event(db, m, "summary.revision_file_saved", {})
                self._save(db, m)
            # Only drop our hidden link after the new authoritative path commits.
            try:
                rev_export.discard_unused_stage(writer, receipt["stage"])
            except (OSError, LiveError):
                pass  # The public receipt is committed; clean the hidden link at startup.
            return True
        except (OSError, UnicodeError, LiveError):
            return False

    def _recover_revision_exports(self):
        with self.store.read_transaction() as db:
            pending = [r[0] for r in db.execute("SELECT id FROM records WHERE kind=?", (rev_export.RECORD,))]
        for mid in pending:
            if self._complete_revision_export(mid):
                self.publish_index(mid)

    def _cleanup_revision_stages(self, db, meetings=None):
        # Hold the same SQLite writer lock used by prepare/finalize. A live
        # revision in another process cannot lose its not-yet-committed draft.
        if meetings is not None:
            roots = list(dict.fromkeys(
                m.get("output_root") for m in meetings if m.get("directory") and m.get("output_root")
            ))
        else:
            extra_registries = any(
                self.store.path.parent.glob(self.store.path.name + ".temporary-*.sqlite3")
            )
            if extra_registries:
                roots = [
                    r[0] for r in db.execute(
                        """SELECT DISTINCT json_extract(data,'$.output_root') FROM records
                           WHERE kind='wb_meeting'
                             AND json_extract(data,'$.directory') IS NOT NULL
                             AND json_extract(data,'$.directory') != ''
                             AND json_extract(data,'$.output_root') IS NOT NULL
                             AND json_extract(data,'$.output_root') != ''"""
                    )
                    if r[0]
                ]
            else:
                roots = [str(self.writer.root)]
        for root in roots:
            try:
                writer = self.writer_for({"output_root": root}, existing_registry_only=True)
                if writer is None:
                    continue
                stages = rev_export.registered_stages(writer)
                if not stages:
                    continue
                keep = {row[0] for row in db.execute("""
                    SELECT json_extract(r.data,'$.stage') FROM records r JOIN records m ON m.id=r.id
                    WHERE r.kind=? AND m.kind='wb_meeting' AND json_extract(m.data,'$.output_root')=?""",
                    (rev_export.RECORD, root))}
                for stage in stages:
                    if stage not in keep:
                        rev_export.discard_unused_stage(writer, stage)
            except (OSError, LiveError):
                continue  # A disconnected volume must not prevent other meetings from opening.

    def summary_revision_source(self, db, meeting, anchor, revision):
        if meeting["state"] != "ended":
            return None
        record = self._summary_revision(db, meeting["id"], anchor)
        if not record or record["revision"] != revision or record.get("withdrawn"):
            return None
        segments = {}
        for ref in record["source_refs"]:
            sid = ref["segment_id"]
            row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                             (meeting["id"] + ":" + sid,)).fetchone()
            if row:
                segment = json.loads(row[0])
                if segment["type"] == "transcript.final" and not segment.get("transcript_disputed"):
                    segments[sid] = segment
        return record if _summary_refs_current(record["source_refs"], segments) else None

    def memory_learning_sources(self, db, meeting):
        """Return current source material only. Callers must check learning authorization."""
        self._hydrate_meeting_summary(db, meeting)
        segments = final_segments(self, db, meeting)
        current = {segment["id"]: segment for segment in segments}
        _, result = _current_summary(meeting, segments)
        revisions = [record for record in self._summary_revisions(db, meeting["id"])
                     if not record.get("withdrawn") and _summary_refs_current(record["source_refs"], current)]
        revised_anchors = {record["anchor"] for record in revisions}
        points = [point for point in self._summary_points(result, current)
                  if point["anchor"] not in revised_anchors and point["section"] in {"topics", "decisions"}]
        hints = [{k: point[k] for k in ("text", "source_refs", "section")} for point in points]
        if self.capabilities.get("minutes_v2"):
            from live.minutes_service import original_hints
            v2 = original_hints(self, db, meeting)
            if v2 is not None:
                # Matching legacy anchors cannot authorize new V2 owner edits.
                # Only raw transcript quotes (also used by the ask reader) are hints.
                revisions = []
                hints = [{**point,"section":section} for section in ("topics","decisions")
                         for point in v2[section]]
        verification = []
        rows = db.execute("""SELECT data FROM records WHERE kind='wb_question'
            AND json_extract(data,'$.meeting_id')=? AND json_extract(data,'$.state')='completed'
            ORDER BY id""", (meeting["id"],))
        for row in rows:
            question = json.loads(row[0])
            if question.get("basis_stale") or question.get("memory_used"):
                continue
            answer = question.get("result") or {}
            if not isinstance(answer, dict):
                continue
            refs = answer.get("meeting_evidence") or []
            if not _summary_refs_current(refs, current) or not all(ref.get("quote") for ref in refs):
                continue
            # A meeting-learning grant covers these original transcript
            # excerpts. A research result's remote sources and generated
            # answers have no independent permission to enter this pipeline.
            text = " ".join(ref["quote"] for ref in refs)
            if _VERIFICATION_METHOD.search(text):
                verification.append({"text": text, "source_refs": refs, "question_id": question["id"],
                                     "question_version": question["version"]})
            if len(verification) == 12:
                break
        sources = {"summary_hints": hints, "manual_revisions": revisions, "verification_hints": verification}
        # Anchors are derived from the same excerpt and revisions. Keep the
        # version of previously granted material stable when adding metadata.
        version = digest(encode(sources))
        revisions_version = digest(encode(revisions))
        for hint in hints:
            hint["anchor"] = _summary_point_anchor(hint["section"], hint)
        return {"version": version, "revisions_version": revisions_version, **sources}

    def summary_revisions(self, principal, mid):
        with self.store.read_transaction() as db:
            meeting = self._hydrate_meeting_summary(db, self._meeting(db, principal, mid))
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(meeting["state"] == "ended", "请先结束会议", 409)
            segments = final_segments(self, db, meeting)
            current = {segment["id"]: segment for segment in segments}
            version, result = _current_summary(meeting, segments)
            records = {row["anchor"]: row for row in self._summary_revisions(db, mid)}
            revisions = {anchor: row for anchor, row in records.items() if not row.get("withdrawn")}
            points = [{**point, "revision": records.get(point["anchor"], {}).get("revision", 0)}
                      for point in self._summary_points(result, current) if point["anchor"] not in revisions]
            summary = meeting.get("summary") or {}
            history_only = bool(summary.get("document_revision") or summary.get("minutes_v2_revision"))
            return {"summary_version": version, "points": [] if history_only else points,
                    **({"history_only": True} if history_only else {}), "revisions": [
                {**row, "current_basis": _summary_refs_current(row["source_refs"], current)} for row in revisions.values()
            ]}

    def get_summary_revision(self, principal, mid, anchor, revision):
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            record = self.summary_revision_source(db, meeting, anchor, revision)
            require(record, "修订已更新、撤回或依据已更正", 409)
            return {"anchor": anchor, "revision": revision, "text": record["text"], "section": record["section"]}

    def edit_summary_revision(self, principal, mid, anchor, value, *, withdraw=False):
        with self.store.transaction() as db:
            meeting = self._hydrate_meeting_summary(db, self._meeting(db, principal, mid, True))
            owner = self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(meeting["state"] == "ended", "请先结束会议", 409)
            from live.minutes_document import has_document
            require(withdraw or not has_document(db, meeting), "请在会议纪要正文中修订。", 409)
            if not withdraw and self.capabilities.get("minutes_v2"):
                from live.minutes_service import head
                require(not head(db, meeting), "新版纪要已启用，请从新版入口修订", 409)
            require(re.fullmatch(r"minutes-[a-f0-9]{24}", anchor), "纪要段落无效", 400)
            require(not rev_export.read_receipt(db, mid),
                    "上次修订已保存，请先在会议文件中重试本地归档", 409)
            previous = self._summary_revision(db, mid, anchor)
            revision = previous["revision"] if previous else 0
            require(value.expected_revision == revision, "修订已有新版本，请重新打开纪要", 409)
            related_records = []
            if not withdraw:
                require(not (value.preview_if_related and value.related), "请先预览再确认关联修订", 400)
                if value.preview_if_related or value.related:
                    require(not previous or previous.get("withdrawn"), "该段已有人工修订，请重新打开纪要", 409)
            if withdraw:
                require(previous and not previous.get("withdrawn"), "修订已撤回", 409)
                db.execute("PRAGMA secure_delete=ON")
                record = {**previous, "text": "", "withdrawn": True}
            else:
                if value.summary_version or meeting.get("summary", {}).get("basis_stale"):
                    version, _ = _current_summary(meeting, final_segments(self, db, meeting))
                    require(version and version == value.summary_version, "纪要依据已变化，请核对后重新打开", 409)
                text = value.text.strip()
                require(text and not re.search(r"[\x00-\x1f\x7f]", text), "请填写一段修订内容", 400)
                if previous and not previous.get("withdrawn"):
                    require(self.summary_revision_source(db, meeting, anchor, revision),
                            "原话已有更正，请从当前纪要重新修订", 409)
                    if text == previous["text"]:
                        return {"anchor": anchor, "revision": revision, "withdrawn": False}
                    record = {**previous, "text": text}
                else:
                    segments = final_segments(self, db, meeting)
                    current = {segment["id"]: segment for segment in segments}
                    version, result = _current_summary(meeting, segments)
                    require(version and version == value.summary_version, "纪要已有新版本，请重新打开", 409)
                    points = {item["anchor"]: item for item in self._summary_points(result, current)}
                    point = points.get(anchor)
                    require(point, "该段落已不在当前纪要中", 409)
                    require(text != point["text"].strip(), "请写明你要修订的内容", 400)
                    records = {row["anchor"]: row for row in self._summary_revisions(db, mid)}

                    def new_record(item, corrected):
                        return {"anchor": item["anchor"], "meeting_id": mid, "section": item["section"],
                                "source_refs": item["source_refs"], "summary_version": version,
                                "created_at": time.time(), "text": corrected, "withdrawn": False}

                    record = new_record(point, text)
                    if value.preview_if_related or value.related:
                        previews = _related_previews(meeting, version, point, revision, text,
                                                     points.values(), records, current)
                        if previews or value.related:
                            require(meeting["summary"]["state"] not in {"pending", "running"},
                                    "纪要正在更新，请稍后重新打开", 409)
                        if value.preview_if_related and previews:
                            return {"preview": list(previews.values())}
                        require(len({item.anchor for item in value.related}) == len(value.related), "关联段落重复", 400)
                        for item in value.related:
                            proposal = previews.get(item.anchor)
                            require(proposal and proposal["expected_revision"] == item.expected_revision
                                    and proposal["preview_id"] == item.preview_id,
                                    "关联段落已变化，本次未保存。请重新打开纪要", 409)
                            target = new_record(points[item.anchor], proposal["after"])
                            related_records.append((target, item.expected_revision))
                    count = sum(not row.get("withdrawn") for row in records.values())
                    require(count + 1 + len(related_records) <= _SUMMARY_REVISION_LIMIT, "这场会议的修订已达上限", 409)
            invalidated = set()
            for entry, expected in [(record, revision), *related_records]:
                entry.update(author_id=owner["id"], revision=expected + 1, updated_at=time.time())
                self.store._put(db, SUMMARY_REVISION_RECORD, mid + ":" + entry["anchor"], entry)
                if expected:
                    invalidated.add((entry["anchor"], expected))
            self._sync_summary_file_with_revisions(db, meeting, withdraw=withdraw)
            self.business_memory.refresh_learning_sources(db, meeting, invalidated_revisions=invalidated)
            result = {"anchor": anchor, "revision": record["revision"], "withdrawn": withdraw}
        if not self._complete_revision_export(mid):
            result["archive_pending"] = True
        if self.publish_index(mid) == "save_failed":
            result["archive_pending"] = True
        self._notify_work("learning")
        return result

    def start_recording(self, principal, mid, value):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            require(m["state"] == "active" and m.get("input_kind", "live") == "live", "请先创建实时会议", 409)
            require(len(set(value.sources)) == len(value.sources), "音源重复", 400)
            recordings = m.setdefault("recordings", [])
            require(not any(r["state"] == "recording" for r in recordings), "请先停止当前录音", 409)
            require(not any(r["epoch"] == value.recording_id for r in recordings), "录音标识已使用", 409)
            if value.speaker_ready or value.settings_revision is not None or value.provider not in LOCAL_SPEECH_PROVIDERS:
                self._register_speech_capture(m, value)
            if isinstance(m.get("capture"), dict):
                m["capture"].pop("interrupted_code", None)
                m["capture"].pop("interrupted_epoch", None)
            for source in value.sources:
                path = f"{m['directory']}/01-原始音频-{source}-{value.recording_id}.caf"
                require(not self.writer_for(m).path(path).exists(), "录音文件已存在", 409)
                recordings.append({"id": value.recording_id + ":" + source, "epoch": value.recording_id,
                    "provider": value.provider,
                    "keep_original_caf": self.provider_settings.current.keep_original_caf,
                    "archive_state": "pending",
                    "source": source, "path": path, "state": "recording", "started_at": time.time()})
            self._event(db, m, "recording.started", {"recording_id": value.recording_id, "sources": value.sources})
            self._save(db, m)
            response = {"recording_directory": str(self.writer_for(m).path(m["directory"])), "capture_epoch": value.recording_id}
            response["speaker_live"] = {"enabled": False}
            if value.speaker_ready and (speakers := getattr(self, "speaker_local", None)):
                response["speaker_live"] = speakers.register_capture_in(db, m, value.recording_id, value.sources)
            if value.provider == "qwen_local":
                from live.transcript_refiner import collect_speech_hotwords
                response["hotwords"] = collect_speech_hotwords(self, db, m, limit=40, max_bytes=400)
            return response

    def _recording_event(self, m, value):
        recording = next((r for r in m.get("recordings", []) if r["epoch"] == value.capture_epoch and r["source"] == value.source), None)
        require(recording is not None, "录音未登记", 409)
        require(value.state in {"saved", "partial", "missing", "failed"}, "录音状态无效", 400)
        file_identity = None
        closed_without_audio = False
        try:
            path = self.writer_for(m).path(recording["path"])
            file_identity = identity(path) if path.is_file() else None
            closed_without_audio = value.state == "missing" and value.frames_received == 0 and not path.exists()
        except (OSError, LiveError):
            if value.state != "failed":
                raise
        tracked_capture = value.capture_epoch in m.get("capture_epochs", {})
        size = file_identity[2] if file_identity is not None else 0
        saved = value.state in {"saved", "partial"} and size > 0 and (not tracked_capture or bool(value.frames_received))
        state = value.state if saved or value.state == "failed" else "missing"
        recording.update(state=state, bytes=size, duration_ms=value.audio_end_ms or 0,
                         finished_at=time.time(), frames_received=value.frames_received)
        if state == "failed":
            recording["error"] = value.detail or "录音关闭后无法确认保存。"
        else:
            recording.pop("error", None)
        recording["closed_identity"] = file_identity if saved else None
        if tracked_capture:
            recording["closed_without_audio"] = closed_without_audio
        if m.get("state") == "ended":
            self._schedule_merged_audio_if_needed(m)

    def _archive_file(self, db, m, kind, content, name, *, prepared=None):
        if prepared is not None:
            record, stage = prepared[kind]
            if stage:
                try:
                    try:
                        stage.publish()
                    except FileExistsError:
                        # A manual file appeared during preparation. Keep it
                        # and atomically reserve a different immutable version.
                        # One extra link at most under the shared writer.
                        # A second collision is reported for a fresh retry.
                        match = re.search(r"-v(\d+)\.md$", stage.name)
                        version = int(match[1]) + 1 if match else 2
                        alternate = f"{name}-v{version}.md"
                        stage.publish(alternate)
                        record["path"] = m["directory"] + "/" + alternate
                except (OSError, LiveError):
                    record.update(state="save_failed", error="文件已变化或无法写入，原件保留")
        else:
            record, _ = self._prepare_base_file(m, kind, content, name)
        m.setdefault("base_files", {})[kind] = record
        if record["path"] not in m.setdefault("base_file_paths", []):
            m["base_file_paths"].append(record["path"])
        return record

    def _prepare_base_file(self, m, kind, content, name, stack=None, folder=None):
        wanted = digest(content)

        def on_disk_hash(path):
            if kind == "transcript":
                # The transcript receipt is over actual bytes. A user-edited
                # file need not still be UTF-8 and must not prevent a new copy.
                return hashlib.sha256(path.read_bytes()).hexdigest()
            try:
                return digest(path.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                # An externally edited status file must not roll back a stop.
                # Treat it as different and leave the original untouched.
                return None

        current = m.get("base_files", {}).get(kind)
        path = m["directory"] + "/" + name + ".md"
        if current and current.get("hash") == wanted and current.get("path"):
            cur_name = current["path"].rsplit("/", 1)[-1]
            if cur_name == f"{name}.md" or re.fullmatch(re.escape(name) + r"-v\d+\.md", cur_name):
                try:
                    cur_path = self.writer_for(m).path(current["path"])
                    if cur_path.is_file() and on_disk_hash(cur_path) == wanted:
                        if stack is None:
                            current.update(state="saved", updated_at=time.time())
                            current.pop("error", None)
                            return current, None
                        path = current["path"]
                except (OSError, LiveError):
                    pass
        stage = None
        record = {"path": path, "state": "saved", "hash": wanted, "updated_at": time.time()}
        try:
            destination = self.writer_for(m).path(path)
            if destination.exists() and (not destination.is_file() or on_disk_hash(destination) != wanted):
                version = 2
                while self.writer_for(m).path(m["directory"] + "/" + name + f"-v{version}.md").exists():
                    version += 1
                path = m["directory"] + "/" + name + f"-v{version}.md"
                record["path"] = path
            writer = self.writer_for(m)
            if stack is None:
                writer.write(path, content)
            else:
                require(folder is not None and folder.still_named(), "会议文件夹已变化", 409)
                stage = stack.enter_context(prepare_file(
                    writer, folder, Path(path).name, archive_slot(m["id"], kind), content, wanted))
        except (OSError, LiveError) as exc:
            record.update(state="save_failed", error=str(exc) if isinstance(exc, LiveError) else "无法写入目录")
        return record, stage

    def _write_original_transcript(self, db, meeting, segments, *, reading_source=None, prepared=None):
        content = None if prepared is not None else render_transcript(meeting, segments)
        record = self._archive_file(db, meeting, "transcript", content, "02-全量转录", prepared=prepared)
        reading = meeting.get("transcript_reading")
        if reading and record.get("state") == "saved":
            # Register the exact canonical file/hash and the prose set it
            # contains. Later recording metadata need not match archived labels.
            source = reading_source if reading_source is not None else reading_source_signature(segments)
            reading["original_basis"] = {"source": source, "hash": record["hash"]}
            reading.pop("needs_original_pass", None)
            if reading.get("state") == "save_failed" and reading.get("failure") == "original":
                reading.update(state="pending")
        return record

    def _saved_file_exists(self, meeting, record):
        try:
            return record.get("state") == "saved" and self.writer_for(meeting).path(record["path"]).is_file()
        except (OSError, LiveError):
            return False

    def _stop_pending_summary(self, db, meeting, *, defer_file=False):
        _revoke_unconsumed_end_grant(meeting)
        summary = meeting.get("summary") or {}
        if summary.get("state") not in {"pending", "running"}:
            return
        self._end_attempt(db, meeting, "permission_revoked", "permission_revoked")
        from live.minutes_document import document_revision
        if not (
            summary.get("result")
            or summary.get("has_result")
            or document_revision(db, meeting)
            or self._legacy_correction_in_use(db, meeting)
        ):
            summary["result"] = None
            base_sum = (meeting.get("base_files") or {}).get("summary")
            if isinstance(base_sum, dict):
                base_sum["state"] = "stale"
            if defer_file:
                meeting["transcript_archive_pending"] = True
                meeting["transcript_archive_reading_refresh"] = False
                reading = meeting.get("transcript_reading")
                if meeting.get("state") == "ended" and isinstance(reading, dict) and reading.get("state") != "pending":
                    reading["state"] = "pending"
            else:
                status = render_summary(meeting, final_segments(self, db, meeting), status=summary["state"])
                rec = self._archive_file(db, meeting, "summary", status, "03-会议纪要-状态")
                if rec.get("state") != "saved":
                    meeting["transcript_archive_pending"] = True
                    meeting["transcript_archive_reading_refresh"] = False
                    reading = meeting.get("transcript_reading")
                    if meeting.get("state") == "ended" and isinstance(reading, dict):
                        if reading.get("state") != "pending":
                            reading["state"] = "pending"
                        reading["not_before"] = max(
                            float(reading.get("not_before") or 0.0),
                            time.time() + IMPORT_ARCHIVE_DEBOUNCE_SECONDS,
                        )

    def _summary_allowed(self, db, meeting, claimed=None):
        # Synthetic summaries also require the original explicit permission.
        return bool((meeting.get("permissions") or {}).get("model")
                    and self.meeting_model_allowed(db, meeting, claimed))

    def _deferred_import_archive(self, meeting):
        return meeting.get("input_kind") == "audio_file" and self._deferred_transcript_archive(meeting)

    def _pending_archive(self, db, mid, pending):
        row = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()
        eligible = {"pause": self._paused_archive_due, "reading": self._deferred_transcript_archive}[pending]
        if row and eligible(m := json.loads(row[0])):
            return self._hydrate_meeting_summary(db, m)

    def _archive_status(self, db, m, segments, fingerprint, *, transcript_segments=None):
        """Return (status file to write, existing draft revision to retain, automatic grant).

        A previous attempt keeps its own failure receipt, separate from the
        draft. Only an unattempted End with a persisted end_grant can use the
        automatic generation grant.
        """
        from live.minutes_document import document_revision
        old = m.get("summary", {})
        state = old.get("state")
        if old.get("result") or old.get("has_result"):
            return None, None, None
        if state in {"pending", "running"} and old.get("target", old.get("fingerprint")) != fingerprint:
            return "failed", None, None
        summary = m.get("base_files", {}).get("summary", {})
        if state not in {None, "local_only"}:
            needs_status = old.get("error") == "context_changed" or not self._saved_file_exists(m, summary)
            return (state if needs_status else None), None, None
        if revision := document_revision(db, m):
            return None, revision, None
        end_granted = _has_valid_end_grant(m)
        if "post_minutes" in m:
            # Only the initial End can spend this permission. A passive
            # archive, sync, edit or upgrade must never re-send old text.
            from live.minutes_scope import automatic_grant
            full = segments if transcript_segments is None else transcript_segments
            if end_granted and m["state"] == "ended" and full:
                if grant := automatic_grant(self, db, m):
                    return "pending", None, grant
        else:
            if (
                end_granted
                and m["state"] == "ended"
                and segments
                and not (self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m))
                and self._auto_summary_enabled(m)
                and self._summary_allowed(db, m)
            ):
                return "pending", None, None
        if old.get("fingerprint") != fingerprint or not self._saved_file_exists(m, summary):
            return "local_only", None, None
        return None, None, None

    @contextmanager
    def _archive_transaction(self, mid, pending, publisher):
        # Never acquire a writer while staging. The original pending bit is
        # the retry intent if a different capture, edit or deletion wins.
        before = None
        if pending and publisher:
            # _archive_status checks for an existing owner draft. Use the
            # same restore fence as the minutes reader, including after boot.
            with self.store.read_transaction(fenced=True) as db:
                before = self._pending_archive(db, mid, pending)
                if before and before.get("input_kind", "live") == "live":
                    rows = final_segments(self, db, before, include_disputed=True)
                    segments = [s for s in rows if not s.get("transcript_disputed")]
                    fingerprint = transcript_fingerprint(segments)
                    plan = self._archive_status(db, before, segments, fingerprint, transcript_segments=rows)
        with ExitStack() as stack:
            files = None
            folder = None
            if before and before.get("input_kind", "live") == "live":
                try:
                    with self.store.read_transaction() as db:
                        folder = stack.enter_context(self._bound_reading_directory(db, before, self.writer_for(before)))
                except (OSError, LiveError):
                    pass  # Both receipts will record a recoverable failure.
                files = {"transcript": self._prepare_base_file(
                    before, "transcript", render_transcript(before, rows), "02-全量转录", stack, folder)}
                status, _, _ = plan
                if status:
                    preview = before
                    if before.get("summary", {}).get("state") in {None, "local_only"}:
                        v2 = status == "pending" and self.capabilities.get("minutes_v2")
                        preview = {**before, "summary": {"minutes_v2_requested": v2}}
                    files["summary"] = self._prepare_base_file(
                        before, "summary", render_summary(preview, segments, status=status), "03-会议纪要-状态", stack, folder)
            with self.store.transaction() as db:
                if pending:
                    m = self._pending_archive(db, mid, pending)
                else:
                    m = self._hydrate_meeting_summary(db, self.store._get(db, "wb_meeting", mid))
                if pending and publisher and (m != before or publisher is not self.background_archives):
                    m = None
                if m and files is not None and (rows != final_segments(self, db, m, include_disputed=True)
                                               or plan != self._archive_status(db, m, segments, fingerprint, transcript_segments=rows)):
                    m = None
                if m and files is not None and not self._reading_folder_ready(db, m):
                    for kind, (record, _) in files.items():
                        record.update(state="save_failed", error="会议文件夹已变化")
                        files[kind] = record, None
                yield db, m, files, plan if files is not None else None, folder.identity() if folder else None

    def archive_meeting(self, mid, *, pending=None):
        publisher = self.background_archives
        pause_snapshot = None
        index_due = False
        with self._archive_transaction(mid, pending, publisher) as (db, m, files, plan, directory_id):
            if not m:
                return None
            require(m["state"] in {"active", "ended"}, "会议已清理或正在删除", 409)
            grant_state, _, _ = _inspect_end_grant(m)
            end_granted = _has_valid_end_grant(m)
            if grant_state == "invalid":
                self._event(db, m, "summary.end_grant_invalid", {})
            # A deferred import edits an existing archive. Check its ownership
            # again inside the writing transaction, including on startup retry.
            # The first archive may still create the meeting folder.
            deferred_import = self._deferred_import_archive(m)
            if deferred_import and _has_existing_archive_footprint(m) and not self._reading_folder_ready(db, m):
                if grant_state == "invalid" or (grant_state == "present" and not end_granted):
                    _consume_end_grant(m)
                m["transcript_reading"].update(state="save_failed", failure="original")
                self._save(db, m)
                return m
            transcript_segments = final_segments(self, db, m, include_disputed=True)
            segments = [s for s in transcript_segments if not s.get("transcript_disputed")]
            refresh = m.get("transcript_archive_pending")
            fingerprint = transcript_fingerprint(segments)
            old = m.get("summary", {})
            transcript = m.get("base_files", {}).get("transcript", {})
            status, revision, grant = plan or self._archive_status(
                db, m, segments, fingerprint, transcript_segments=transcript_segments)
            reading = m.get("transcript_reading")
            allow_auto_claim_audit = (
                end_granted
                and not (self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m))
                and ("post_minutes" not in m or (self._auto_summary_enabled(m) and self._summary_allowed(db, m)))
            )
            reading_source = reading_source_signature(transcript_segments) if reading else None
            normal_archive_write = (refresh or old.get("latest_fingerprint", old.get("fingerprint")) != fingerprint
                                    or not self._saved_file_exists(m, transcript))
            reading_basis_needed = (reading and reading.get("needs_original_pass") and
                                    (reading.get("original_basis") or {}).get("source") != reading_source)
            if normal_archive_write or (reading_basis_needed and self._reading_folder_ready(db, m)):
                original = self._write_original_transcript(
                    db, m, transcript_segments, reading_source=reading_source, prepared=files)
                if original.get("state") != "saved" and (deferred_import or m["state"] == "ended"):
                    # Keep the pending flag (and valid end_grant) until we can
                    # prove the new original was saved; consume stale/invalid grants.
                    if grant_state == "invalid" or (grant_state == "present" and not end_granted):
                        _consume_end_grant(m)
                    if reading:
                        reading.update(state="save_failed", failure="original")
                    m["transcript_archive_pending"] = True
                    if m["state"] == "ended":
                        m["transcript_archive_reading_refresh"] = False
                    self._save(db, m)
                    return m

            # A passive archive is not consent to regenerate a delivered or attempted summary.
            if old.get("state") in {"pending", "running"} and old.get("target", old.get("fingerprint")) != fingerprint:
                self._invalidate_summary(db, m)
            if old.get("result") or old.get("has_result"):
                if old.get("fingerprint") != fingerprint:
                    old["basis_stale"] = True
                if not old.get("result"):
                    old["incomplete"] = True
                old["latest_fingerprint"] = fingerprint
            elif revision:
                m["summary"] = {**old, "latest_fingerprint": fingerprint, "document_revision": revision}
            elif old.get("state") not in {None, "local_only"}:
                old["latest_fingerprint"] = fingerprint
            else:
                if ("post_minutes" in m and end_granted and not grant and m["state"] == "ended"
                        and transcript_segments and m["post_minutes"].get("enabled")
                        and not m.get("display_shared")
                        and (m.get("local_only") or {}).get("state") == "stopping_external"):
                    from live.post_minutes import stop_basis
                    m["post_minutes_wait"] = stop_basis(self, m, transcript_segments)
                if status:
                    m["summary"] = {"state": "local_only", "fingerprint": fingerprint,
                                    "generation": old.get("generation", 0) + 1}
                    if status == "pending":
                        self._queue_summary(db, m, fingerprint, grant=grant)
                    self._event(db, m, "meeting.archived", {"segment_count": len(segments)})
            if status:
                content = None if files is not None else render_summary(m, segments, status=status)
                self._archive_file(db, m, "summary", content, "03-会议纪要-状态", prepared=files)
            if m["state"] == "ended":
                if allow_auto_claim_audit and hasattr(self, "_maybe_queue_auto_claim_audit"):
                    self._maybe_queue_auto_claim_audit(db, m, segments, fingerprint)
            if grant_state in {"present", "invalid"}:
                # Consume after persisting the queue decisions (or confirming no
                # task should run), in the same transaction. Keep the marker key
                # so later passive refreshes or permission toggles never re-fire.
                _consume_end_grant(m)
            if refresh:
                transcript = m["base_files"]["transcript"]
                # A late audio receipt may already have indexed this sequence
                # while the transcript was stale. Give the completed archive
                # its own snapshot rather than clobbering the existing name.
                if files is not None and m.get("index_path") == m["directory"] + f"/index-{m['seq']:08d}.md":
                    self._event(db, m, "meeting.archived", {"segment_count": len(segments)})
                if job := m.get("audio_import"):
                    job.update(transcript_path=transcript["path"], transcript_state=transcript["state"])
                transcript_saved = transcript["state"] == "saved"
                status_saved = (not status) or (
                    (m.get("base_files", {}).get("summary") or {}).get("state") == "saved"
                )
                index_due = files is not None and directory_id is not None and transcript_saved
                if transcript_saved and not status_saved:
                    # Original succeeded but 03-会议纪要-状态 failed. Preserve
                    # recovery responsibility with backoff so online workers
                    # retry without re-queuing models or starving other meetings.
                    m["transcript_archive_pending"] = True
                    m["transcript_archive_reading_refresh"] = False
                    if reading:
                        reading["state"] = "pending"
                        reading["not_before"] = max(
                            float(reading.get("not_before") or 0.0),
                            time.time() + IMPORT_ARCHIVE_DEBOUNCE_SECONDS,
                        )
                elif transcript_saved and status_saved and (not index_due or reading):
                    m.pop("transcript_archive_pending", None)
                    m.pop("transcript_archive_reading_refresh", None)
                if index_due and reading and status_saved:
                    # The reading stays pending until its local index has a receipt.
                    # A restart must not need to replay the End or queue a model.
                    reading["index_directory"] = directory_id
            self._save(db, m)
            if index_due and not reading:
                # A pause has no reading job. Keep its original intent until
                # the index receipt commits against this exact saved snapshot.
                pause_snapshot = self.store._get(db, "wb_meeting", mid)
            if m["state"] == "ended":
                if self.store.sync_dirty_segment_fts(db):
                    self.store.optimize_segment_fts(db, incremental=True)
                self.business_memory.schedule(db, m)
        reading = m.get("transcript_reading") or {}
        if reading.get("state") == "pending" and time.time() > reading["not_before"]:
            self.publish_transcript_reading(mid)
            with self.store.read_transaction() as db:
                fresh = self._read_reading_meeting(db, mid)
                if fresh is not None:
                    m = self._hydrate_meeting_summary(db, fresh)
        if files is None:
            self.publish_index(mid, reading_refresh=deferred_import)
        elif pause_snapshot:
            self._publish_archive_index(mid, publisher, directory_id, expected=pause_snapshot)
        if named := getattr(self, "speaker_named_reading", None):
            named.sweep(mid)
        notify_scopes = []
        if m["state"] == "ended":
            notify_scopes.extend(("audio", "learning"))
        if (m.get("transcript_reading") or {}).get("state") == "pending":
            notify_scopes.append("reading")
        self._notify_work(*notify_scopes)
        return m

    def _summary_term_corrections(self, db, meeting, segments, *, questions=None):
        """Full ordered set of owner-confirmed term corrections valid for this meeting."""
        current = {s["id"]: s for s in segments}
        term_corrections = []
        if questions is None:
            questions = sorted(self._items(db, "wb_question", meeting["id"]), key=lambda q: q["id"])
        for question in questions:
            if len(term_corrections) >= MAX_SUMMARY_TERM_CORRECTIONS:
                break
            if (question.get("project_id") != meeting["project_id"] or question.get("meeting_id") != meeting["id"]
                    or question.get("basis_stale") or has_local_material(question)):
                continue
            term_corr = question.get("summary_term_correction")
            if not (isinstance(term_corr, dict) and term_corr.get("enabled") is True
                    and term_corr.get("version") == question.get("version")
                    and question.get("state") not in {"cancelled", "superseded"}
                    and _summary_refs_current(question.get("source_refs") or [], current)):
                continue
            bounded = _bounded_term_diff_pair(term_corr.get("from_title"), term_corr.get("confirmed_title"), limit=120)
            if not bounded:
                continue
            bounded_from, bounded_confirmed = bounded
            term_corrections.append({
                "question_id": question["id"],
                "version": question["version"],
                "original_title": bounded_from,
                "confirmed_title": bounded_confirmed,
                "source_refs": [
                    {"segment_id": r["segment_id"], "revision": r["revision"]}
                    for r in question.get("source_refs") or []
                ],
            })
        return term_corrections

    def _summary_card_hints(self, db, meeting, segments, selected=None, *, questions=None):
        """Hints from this meeting only; freeze the exact inputs across requests."""
        current = {s["id"]: s for s in segments}
        references, follow_ups, inputs = [], [], {}
        if questions is None:
            questions = sorted(self._items(db, "wb_question", meeting["id"]), key=lambda q: q["id"])
        for question in questions:
            qid = question["id"]
            if selected is not None and qid not in selected:
                continue
            if (question.get("project_id") != meeting["project_id"] or question.get("meeting_id") != meeting["id"]
                    or question.get("state") != "completed" or question.get("basis_stale")
                    or question.get("detection_context") != "meeting"
                    or question.get("answer_context") != "no_memory"
                    or question.get("memory_used") or has_local_material(question)):
                continue
            refs = question.get("source_refs", [])
            dependencies = question.get("transcript_dependencies", [])
            if not isinstance(refs, (list, tuple)) or not isinstance(dependencies, (list, tuple)):
                continue
            if not _summary_refs_current([*refs, *dependencies], current):
                continue
            result = question.get("result") or {}
            if not isinstance(result, dict):
                continue
            contributed = False
            if (len(references) < 12 and question.get("evidence_need") == "public"
                    and result.get("evidence_status") == "supported" and not result.get("meeting_evidence")):
                brief = result.get("brief") or {}
                short_answer = brief.get("short_answer") if isinstance(brief, dict) else None
                if isinstance(short_answer, str) and short_answer.strip():
                    references.append({"question": question["title"][:80], "verified_brief": short_answer.strip()[:160]})
                    contributed = True
            if result.get("meeting_resolution") == "follow_up":
                refs = result.get("meeting_evidence") or []
                if _summary_refs_current(refs, current) and all(ref.get("quote") for ref in refs):
                    follow_ups.append({"text": "；".join(ref["quote"] for ref in refs)[:500], "source_refs": [
                        {k: ref[k] for k in ("segment_id", "revision")} for ref in refs]})
                    contributed = True
            if contributed:
                inputs[qid] = [question["version"], question["generation"]]
        term_corrections = self._summary_term_corrections(db, meeting, segments, questions=questions)
        return {"verified_references": references, "follow_ups": follow_ups,
                "owner_term_corrections": term_corrections, "summary_card_inputs": inputs}

    def _fetch_summary_hint_segments(self, db, meeting, questions):
        needed_ids = set()
        mid = meeting["id"]
        pid = meeting["project_id"]
        for q in questions:
            if q.get("project_id") != pid or q.get("meeting_id") != mid or q.get("basis_stale"):
                continue
            result = q.get("result")
            evidence = result.get("meeting_evidence") if isinstance(result, dict) else None
            for refs in (q.get("source_refs"), q.get("transcript_dependencies"), evidence):
                if not isinstance(refs, (list, tuple)):
                    continue
                for ref in refs:
                    if isinstance(ref, dict) and isinstance(ref.get("segment_id"), str) and ref["segment_id"]:
                        needed_ids.add(ref["segment_id"])
        if not needed_ids:
            return []
        keys = sorted(f"{mid}:{sid}" for sid in needed_ids)
        segments = []
        for offset in range(0, len(keys), 200):
            chunk = keys[offset:offset + 200]
            placeholders = ",".join("?" for _ in chunk)
            for (raw,) in db.execute(
                f"SELECT data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                chunk,
            ):
                seg = json.loads(raw)
                if seg.get("type") == "transcript.final" and not seg.get("transcript_disputed"):
                    segments.append(seg)
        return segments

    def _summary_card_hints_current(self, db, meeting, work, segments=None):
        check_terms = "owner_term_corrections" in work
        selected = work.get("summary_card_inputs", {})
        if not check_terms and not selected:
            return True
        questions = None
        if segments is None:
            questions = sorted(self._items(db, "wb_question", meeting["id"]), key=lambda q: q["id"])
            if not questions:
                return (not check_terms or not work.get("owner_term_corrections")) and not selected
            segments = self._fetch_summary_hint_segments(db, meeting, questions)
        if check_terms:
            if self._summary_term_corrections(db, meeting, segments, questions=questions) != work.get("owner_term_corrections"):
                return False
        if not selected:
            return True
        fresh = self._summary_card_hints(db, meeting, segments, selected, questions=questions)
        return all(fresh[key] == work.get(key) for key in ("verified_references", "follow_ups", "summary_card_inputs"))

    def _cached_transcript_basis(self, db, meeting, *, include_v2_digest=False):
        """Return (transcript_fingerprint, v2_transcript_digest_or_none) with trigger-backed invalidation."""
        if include_v2_digest:
            from live.minutes_restore import check_current
            check_current(self.store, db)
        cache = _store_transcript_basis_cache(self.store)
        cache_key = None
        external_version = None
        db_path = None
        stat_id = None
        if cache is not None:
            tx = getattr(self.store._tx_local, "active", {}).get(db)
            if tx is not None:
                is_read_only, before_changes, _entry_wv, _entry_files = tx
                if is_read_only or db.total_changes == before_changes:
                    external_version = self.store.snapshot_external_version(db)
                    if external_version is not None:
                        db_path = self.store._resolved_path
                        try:
                            st = os.stat(db_path)
                            stat_id = (st.st_dev, st.st_ino)
                        except OSError:
                            stat_id = None
                        if stat_id is not None:
                            try:
                                row = db.execute(
                                    "SELECT seq FROM wb_speaker_dep_seq WHERE scope=?",
                                    (f"seg:{meeting['id']}",),
                                ).fetchone()
                                seg_seq = int(row[0]) if row else 0
                            except sqlite3.Error:
                                seg_seq = None
                            if seg_seq is not None:
                                fence = getattr(self.store, "_minutes_restore_fence", None) if include_v2_digest else None
                                fence_token = fence.token(db) if fence is not None else None
                                recordings_sig = tuple(
                                    (r.get("id"), r.get("started_at"))
                                    for r in (meeting.get("recordings") or ())
                                )
                                cache_key = (
                                    db_path,
                                    stat_id[0],
                                    stat_id[1],
                                    external_version,
                                    fence_token,
                                    meeting["id"],
                                    seg_seq,
                                    recordings_sig,
                                )
                                hit = cache.get(cache_key)
                                if hit is not None and (not include_v2_digest or hit[1] is not None):
                                    return hit

        if include_v2_digest:
            from live.minutes_service import _basis_digest
            all_segments = final_segments(self, db, meeting, include_disputed=True)
            non_disputed = [s for s in all_segments if not s.get("transcript_disputed")]
            fp = transcript_fingerprint(non_disputed)
            v2_digest = _basis_digest(all_segments, [])
        else:
            segments = final_segments(self, db, meeting, include_disputed=False)
            fp = transcript_fingerprint(segments)
            v2_digest = None

        value = (fp, v2_digest)
        if cache_key is not None and cache is not None:
            try:
                st_after = os.stat(db_path)
                if ((st_after.st_dev, st_after.st_ino) == stat_id
                        and self.store.snapshot_external_version(db) == external_version):
                    cache.put(cache_key, value)
            except OSError:
                pass
        return value

    def summary_work(self, principal):
        pid = principal["project_id"]
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            has_pending = db.execute(
                f"""SELECT 1 FROM records INDEXED BY idx_wb_m_summary_state_v2
                    WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE}
                      AND json_extract(data,'$.summary.state')='pending'
                      AND json_extract(data,'$.state')='ended'
                      AND json_extract(data,'$.project_id')=?
                    LIMIT 1""",
                (pid,),
            ).fetchone()
            if not has_pending:
                return None
        with self.store.transaction() as db:
            self.store._acl(db, principal, pid, {"agent"})
            pending_meetings = sorted(
                (json.loads(r[0]) for r in db.execute(
                    f"""SELECT data FROM records INDEXED BY idx_wb_m_summary_state_v2
                        WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE}
                          AND json_extract(data,'$.summary.state')='pending'
                          AND json_extract(data,'$.state')='ended'
                          AND json_extract(data,'$.project_id')=?""",
                    (pid,),
                )),
                key=lambda m: (m.get("created_at", 0), m["id"]),
            )
            for m in pending_meetings:
                summary = m.get("summary", {})
                if m["project_id"] != pid or m["state"] != "ended" or summary.get("state") != "pending":
                    continue
                self._hydrate_meeting_summary(db, m)
                summary = m.get("summary", {})
                if not self._grant_current(db, m):
                    self._stop_pending_summary(db, m)
                    self._save(db, m)
                    continue
                draft_only_v2 = bool(
                    self.capabilities.get("minutes_v2")
                    and (summary.get("minutes_v2_requested") or summary.get("attempt", {}).get("trigger") == "automatic")
                    and summary.get("minutes_mode") == "draft"
                    and summary.get("draft_grant")
                )
                if not draft_only_v2 and (
                    self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m)
                ):
                    self._stop_pending_summary(db, m)
                    self._save(db, m)
                    continue
                from live.minutes_service import head as minutes_head
                if not self.capabilities.get("minutes_v2") and (summary.get("minutes_v2_requested") or minutes_head(db,m)):
                    self._end_attempt(db,m,"failed","generation_paused")
                    self._save(db,m)
                    continue
                segments = final_segments(self, db, m)
                target = summary.get("target", summary.get("fingerprint"))
                if target != transcript_fingerprint(segments):
                    self._invalidate_summary(db, m)
                    self._save(db, m)
                    continue
                if self.capabilities.get("minutes_v2") and (summary.get("minutes_v2_requested") or summary.get("attempt",{}).get("trigger")=="automatic"):
                    # A pending upgrade from an older build can predate the current guard.
                    if self._legacy_correction_in_use(db, m):
                        summary["minutes_v2_requested"] = False
                        self._end_attempt(db, m, "failed", "draft_changed")
                        self._save(db, m)
                        continue
                    limit = self.capabilities.get("model_request_limit")
                    if isinstance(limit, int) and not isinstance(limit, bool):
                        from live.minutes_pipeline import batches, catalog, draft_estimate_stats
                        v2_segments = final_segments(self, db, m, include_disputed=True)
                        if summary.get("minutes_mode") == "draft":
                            min_calls, _ = draft_estimate_stats(v2_segments, model=self.provider_settings.current.model)
                        else:
                            min_calls = 2 * len(list(batches(catalog(v2_segments)))) + 1
                        if v2_segments and min_calls > limit:
                            self._end_attempt(db, m, "failed", "budget_exhausted", {
                                "category": "request",
                                "stage": "summarizing",
                                "code": "minutes_call_limit_insufficient",
                                "message": f"本场纪要至少需要 {min_calls} 次模型请求，超过当前运行环境单场上限（{limit} 次），未发起请求。",
                            })
                            self._save(db, m)
                            continue
                summary.update(state="running", lease_id=uid("summary"))
                attempt = summary.setdefault("attempt", {})
                attempt["started_at"] = time.time()
                attempt["sources"] = sorted({s["source"] for s in segments if s.get("source") in SOURCE_LABELS})
                self._summary_event(db, m, "started")
                rules, presentation = self.memory_preferences.summary_settings(db, m["project_id"])
                work = {"meeting": m, "segments": segments, "fingerprint": target,
                        "lease_id": summary["lease_id"],
                        # Fixed style choices may shape prose. Project aliases
                        # and speech-only hotwords are not a summary grant.
                        "preference_rules": [rule for rule in rules if rule["kind"] == "style"],
                        "summary_presentation": presentation}
                if self.capabilities.get("minutes_v2") and (
                    summary.get("minutes_v2_requested") or summary.get("attempt", {}).get("trigger") == "automatic"
                ):
                    from live.minutes_service import transcript_snapshot
                    work["segments"], work["minutes_transcript"] = transcript_snapshot(self, db, m)
                    work["minutes_v2_requested"] = True
                    work["draft_only"] = summary.get("minutes_mode") == "draft"
                    work["minutes_owner"] = summary.get("requested_by") or m.get("permissions", {}).get("actor_id")
                elif summary.get("overview_needs_review") and summary.get("result") and not summary.get("regenerate"):
                    current_terms = self._summary_term_corrections(db, m, segments)
                    prior_terms = summary.get("term_corrections") or []
                    if current_terms != prior_terms:
                        self._end_attempt(db, m, "failed", "context_changed", {
                            "category": "request",
                            "stage": "summarizing",
                            "code": "summary_reference_changed",
                            "message": "本场纪要术语更正已变更，请明确选择完整重新生成纪要。",
                        })
                        self._save(db, m)
                        continue
                    work["overview_draft"] = summary["result"]  # For a local merge only.
                    work["summary_presentation"] = summary.get("presentation", {})
                    work["owner_term_corrections"] = prior_terms
                else:
                    work.update(self._summary_card_hints(db, m, segments))
                self._save(db, m)
                return work
        return None

    def check_summary_work(self, principal, work, *, dispatch=None, model=None,
                           request_phase=None, is_correction=None, still_in_flight=False):
        """Recheck immediately before every outbound summary request."""
        is_v2 = bool(work.get("minutes_v2_requested"))
        ctx = self.store.transaction() if dispatch else self.store.read_transaction(fenced=is_v2)
        with ctx as db:
            m = self._meeting(db, principal, work["meeting"]["id"], True)
            self.store._acl(db, principal, m["project_id"], {"agent"})
            summary = m.get("summary", {})
            require(self._grant_current(db, m, work["meeting"]),
                    "本场模型授权已关闭，已停止后续总结请求", 409, code="summary_permission_revoked")
            if is_v2:
                from live.minutes_restore import check_current
                check_current(self.store, db)
            require(m["state"] == "ended" and summary.get("state") == "running"
                    and summary.get("lease_id") == work["lease_id"]
                    and summary.get("target", summary.get("fingerprint")) == work["fingerprint"],
                    "纪要上下文已变化，已停止后续总结请求", 409)
            fp, v2_digest = self._cached_transcript_basis(db, m, include_v2_digest=is_v2)
            require(fp == work["fingerprint"],
                    "纪要上下文已变化，已停止后续总结请求", 409)

            if is_v2:
                require(v2_digest == work["minutes_transcript"], "会议原始依据已变更", 409)
            if dispatch != "dispatched":
                require(self._summary_card_hints_current(db, m, work),
                        "纪要辅助依据已变更，未采用旧结果。请重试生成。", 409, code="summary_reference_changed")

            if dispatch:
                attempt = summary.setdefault("attempt", {})
                if dispatch == "unknown":
                    attempt["request_no"] = attempt.get("request_no", 0) + 1
                    attempt["model"] = model if model in {"deepseek", "openai_compatible"} else "unknown"
                    if request_phase in _SUMMARY_REQUEST_PHASES:
                        attempt["request_phase"] = request_phase
                    else:
                        attempt.pop("request_phase", None)
                    if isinstance(is_correction, bool):
                        attempt["is_correction"] = is_correction
                    else:
                        attempt.pop("is_correction", None)
                    attempt["dispatch"] = "unknown"
                elif not still_in_flight:
                    attempt["dispatch"] = dispatch
                if attempt.get("draft_recipient") and attempt["dispatch"] in ("dispatched", "unknown"):
                    summary["draft_delivery"] = {"recipient": attempt["draft_recipient"], "state": attempt["dispatch"]}
                self._summary_event(db, m, "request")
                self._save(db, m)

    def finish_summary(self, principal, work, result=None, error=None, error_details=None):
        if work.get("minutes_v2_requested") and result is not None:
            from live.minutes_service import finish
            return finish(self, principal, work, result)
        if result is not None:
            result = validate_summary(result, work["segments"])
        with self.store.transaction() as db:
            m = self._hydrate_meeting_summary(db, self._meeting(db, principal, work["meeting"]["id"], True))
            self.store._acl(db, principal, m["project_id"], {"agent"})
            summary = m.get("summary", {})
            if summary.get("state") == "permission_revoked":
                return  # The revocation already recorded a terminal outcome.
            segments = final_segments(self, db, m)
            require(m["state"] == "ended" and summary.get("state") == "running" and summary.get("lease_id") == work["lease_id"]
                    and summary.get("target", summary.get("fingerprint")) == work["fingerprint"]
                    and transcript_fingerprint(segments) == work["fingerprint"], "纪要上下文已变化，忽略旧结果", 409)
            if not self._grant_current(db, m, work["meeting"]):
                result, error, error_details = None, "permission_revoked", None
            elif result is not None and not self._summary_card_hints_current(db, m, work, segments):
                result, error = None, "context_changed"
                error_details = {"category": "request", "stage": "summarizing", "code": "summary_reference_changed",
                                 "message": "纪要辅助依据已变更，未采用旧结果。请重试生成。"}
            attempt = summary.setdefault("attempt", {})
            if result is not None:
                needs_review = overview_needs_review(result["overview"], work["segments"])
                presentation = work.get("summary_presentation", {})
                revisions = self._active_summary_revisions(db, m, work["segments"])
                content = render_summary(m, work["segments"], result, "completed",
                                         overview_needs_review=needs_review, presentation=presentation,
                                         revisions=revisions)
                try:
                    self._publish_summary(m, content)
                except (OSError, UnicodeError, LiveError):
                    attempt["file_state"] = "save_failed"
                    result, error, error_details = None, "save_failed", None
                else:
                    attempt.update(file_state="verified_saved", accepted=True)
                    summary.update(result=result, fingerprint=work["fingerprint"], visible_title=m["title"],
                                   latest_fingerprint=work["fingerprint"], basis_stale=False,
                                   visible_generation=summary["generation"], incomplete=False,
                                   overview_needs_review=needs_review, presentation=presentation)
                    if applied_terms := work.get("owner_term_corrections"):
                        summary["term_corrections"] = applied_terms
                    else:
                        summary.pop("term_corrections", None)
            if result is not None:
                state = "completed"
            else:
                state = error if error in {"permission_revoked", "outcome_unknown"} else "failed"
                if not (summary.get("result") or summary.get("has_result")):
                    self._archive_file(db, m, "summary", render_summary(m, work["segments"], status=state),
                                       "03-会议纪要-状态")
            self._end_attempt(db, m, state, error, error_details)
            self._save(db, m)
            if result is not None:
                self.business_memory.refresh_learning_sources(db, m)
        self.publish_index(m["id"])
        if result is not None:
            self._notify_work("learning")

    def cancel_minutes(self, principal, mid, generation):
        from live.minutes_service import active_minutes, select_meeting

        with self.store.transaction() as db:
            m = select_meeting(self, db, principal, mid, True)
            summary = m.get("summary") or {}
            require(active_minutes(self, m) and generation == summary.get("generation"),
                    "本次整理已结束或已变更，请刷新后查看。", 409)
            uncertain = summary.get("attempt", {}).get("dispatch") == "unknown"
            state = "outcome_unknown" if uncertain else "cancelled"
            # Retire the lease in the same transaction used by dispatch,
            # checkpoint and publish. A late result can only settle its fee.
            self._end_attempt(db, m, state, "minutes_cancelled")
            if not (summary.get("has_result") or summary.get("result")):
                self._archive_file(db, m, "summary", render_summary(m, final_segments(self, db, m), status=state),
                                   "03-会议纪要-状态")
            self._save(db, m)
        self.publish_index(mid)
        return state

    def retry_summary(self, principal, mid, *, regenerate=False, v2=False, confirm_resend=False, draft_only=False,
                      scope=None, scope_version=None):
        with self.store.transaction() as db:
            m = self._hydrate_meeting_summary(db, self._meeting(db, principal, mid, True))
            if not (scope and draft_only and v2):
                require(not self._is_meeting_local_only_active(m), "本场处于仅本机模式，已停止向外部模型发送纪要请求", 409)
                require(not self._has_unapproved_local_only_segments(m),
                        "本场含仅本机期间的发言，请在会议纪要页生成本场纪要", 409)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] == "ended", "请先结束会议", 409)
            from live.minutes_service import head as minutes_head
            from live.minutes_document import has_document
            require(not has_document(db, m) or (v2 and self.capabilities.get("minutes_v2")),
                    "请从当前会议纪要发起重新生成。", 409)
            if v2:
                require(not self._legacy_correction_in_use(db, m),
                        "本场保留了旧版人工修订，请在原纪要中核对。", 409)
            require(self.capabilities.get("minutes_v2") or not minutes_head(db,m),"已有新版事实，只读保留，不从旧版重新派单",409)
            require(not rev_export.read_receipt(db, mid),
                    "上次修订已保存，请先重试本地归档", 409)
            from live.minutes_scope import draft_scope, restricted, valid_choice
            grant = None
            if scope:
                view = draft_scope(self, db, m, principal["id"])
                require(v2 and draft_only and valid_choice(view, scope, scope_version),
                        "转写、权限或文字模型已变化，请核对后重新生成。", 409, code="minutes_scope_changed")
                grant = {"choice": scope, "version": scope_version}
                if view["restricted"]:
                    grant.update(recipient=view["recipient"], private=True)
            else:
                require(not restricted(self, m) and self._summary_allowed(db, m), "本场未启用模型总结", 409)
            require(os.environ.get("VERA_DISABLE_SUMMARY_REGENERATION") != "1",
                    "已暂停重新生成，请保留原纪要并手动核对", 409)
            require(m.get("summary", {}).get("state") not in {"pending", "running"}, "纪要正在生成", 409)
            segments = final_segments(self, db, m)
            # The archive fingerprint excludes disputes. The draft snapshot
            # includes those turns with an explicit uncertainty marker.
            require(bool(segments or (v2 and draft_only and final_segments(self, db, m, include_disputed=True))),
                    "没有可总结的转录内容", 409)
            old = m.get("summary", {})
            require(v2 or old.get("error") != "minutes_cancelled",
                    "本轮已停止，请在「会议纪要」中核对后继续生成。", 409)
            if v2 and (old.get("state") == "outcome_unknown"
                       or old.get("draft_delivery", {}).get("state") == "unknown"):
                require(confirm_resend, "上一次结果未知，再次发送可能重复计费。请确认。", 409)
            fingerprint = transcript_fingerprint(segments)
            if old.get("result") or old.get("has_result"):
                require(old.get("result"), "无法确认完整纪要，请手动核对", 409)
                require(regenerate or (old.get("overview_needs_review") and not old.get("basis_stale")
                                       and old.get("fingerprint") == fingerprint),
                        "请明确选择按最新转写重新生成", 409)
                if not regenerate:
                    current_terms = self._summary_term_corrections(db, m, segments)
                    prior_terms = old.get("term_corrections") or []
                    require(current_terms == prior_terms,
                            "本场纪要术语更正已变更，请明确选择完整重新生成纪要", 409)
                old.setdefault("visible_generation", old.get("generation"))
                old["regenerate"] = regenerate
            else:
                old["fingerprint"] = fingerprint
                transcript_segments = final_segments(self, db, m, include_disputed=True)
                self._write_original_transcript(db, m, transcript_segments)
                if not has_document(db, m):
                    old["minutes_v2_requested"] = bool(v2)
                    self._archive_file(db, m, "summary", render_summary(m, segments, status="pending"), "03-会议纪要-状态")
            old["generation"] = old.get("generation", 0) + 1
            old["latest_fingerprint"] = fingerprint
            old["minutes_v2_requested"] = bool(v2)
            if v2:
                old["minutes_mode"] = "draft" if draft_only else "verify"
            else:
                old.pop("minutes_mode", None)
            if not v2 and self.capabilities.get("minutes_v2"):
                from live.minutes_service import head
                require(not head(db, m), "新版纪要已启用，请从新版入口继续", 409)
            m["summary"] = old
            self._queue_summary(db, m, fingerprint, principal["id"], grant=grant)
            self._event(db, m, "summary.requested", {})
            self._save(db, m)
        self.publish_index(mid)
        self._notify_work()
        return m

    def _save_original_for_reading_only(self, db, meeting):
        segments = final_segments(self, db, meeting, include_disputed=True)
        original = self._write_original_transcript(db, meeting, segments)
        saved = original.get("state") == "saved"
        if saved:
            if meeting.pop("transcript_archive_pending", None) and (job := meeting.get("audio_import")):
                job.update(transcript_path=original["path"], transcript_state=original["state"])
            meeting.pop("transcript_archive_reading_refresh", None)
            self._event(db, meeting, "transcript.local_archive_saved", {})
        else:
            meeting["transcript_reading"].update(state="save_failed", failure="original")
        self._save(db, meeting)
        return saved

    def _refresh_original_in(self, db, meeting):
        if not self._reading_folder_ready(db, meeting):
            meeting["transcript_reading"].update(state="save_failed", failure="original")
            self._save(db, meeting)
            return None
        return self._save_original_for_reading_only(db, meeting)

    def _refresh_original_for_reading(self, mid):
        with self.store.transaction() as db:
            meeting = self._read_reading_meeting(db, mid)
            if not meeting:
                return None
            # The full End job owns this pending marker and its original
            # grants. A reading-only save would clear it without finishing End.
            if self._background_live_archive(meeting):
                return meeting
            # End may commit while an active import's debounce marker is
            # still set. Recovery must finish the outstanding full archive.
            pending_tail = meeting["state"] == "ended" and self._deferred_import_archive(meeting)
            if not pending_tail:
                saved = self._refresh_original_in(db, meeting)
        if pending_tail:
            return self.archive_meeting(mid, pending="reading")
        if saved is not None:
            self._publish_original_reading_refresh(mid, original_saved=saved)
        return meeting

    def _publish_original_reading_refresh(self, mid, *, original_saved):
        # Preserve the original local index maintenance even if saving the
        # canonical transcript failed. Do not make it dependent on HTML I/O.
        self.publish_index(mid, reading_refresh=True)
        if original_saved:
            self.publish_transcript_reading(mid)
        if named := getattr(self, "speaker_named_reading", None):
            named.sweep(mid)

    def retry_original_for_reading(self, principal, mid):
        """Retry the original, completing any outstanding end-of-meeting archive."""
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(self._reading_is_eligible(meeting), "本场未到完整转写归档时点", 409)
            reading = meeting["transcript_reading"]
            require(reading["state"] == "save_failed" and reading.get("failure") == "original",
                    "本场原始转写无需从此入口重试", 409)
            require(self._reading_folder_ready(db, meeting), "无法核对本场会议文件夹", 409)
            pending_tail = meeting["state"] == "ended" and (
                self._deferred_import_archive(meeting)
                or (bool(meeting.get("transcript_archive_pending"))
                    and meeting.get("transcript_archive_reading_refresh") is False)
            )
            if not pending_tail:
                saved = self._save_original_for_reading_only(db, meeting)
        if pending_tail:
            self._flush_pending_transcript_archive(mid, force_reading=True)
        else:
            self._publish_original_reading_refresh(mid, original_saved=saved)
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            return public_reading(meeting)

    def retry_archive(self, principal, mid):
        wake_recordings = False
        document_plan = None
        stale_document = False
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] == "ended", "请先结束会议", 409)
            pending_minutes = rev_export.read_receipt(db, mid)
            if (m.get("base_files", {}).get("minutes_document") or {}).get("state") in {"pending", "save_failed", "outdated"}:
                from live.minutes_document import plan_document, publish_document
                from live.minutes_service import read_draft

                draft = read_draft(self, db, m, principal["id"])
                if draft and not draft["stale"]:
                    document_plan = plan_document(self, db, m, draft, archive=True)
                else:
                    stale_document = True
            for r in m.get("recordings", []):
                if r.get("archive_state") in {"failed", "cleanup_failed"}:
                    r['archive_state'] = 'pending' if r['archive_state'] == 'failed' else 'cleanup'
                    r.pop('archive_error', None)
                    wake_recordings = True
            if (m.get("merged_audio") or {}).get("state") == "failed":
                m["merged_audio"]["state"] = "pending"
                m["merged_audio"].pop("error", None)
                wake_recordings = True
            if pending_minutes:
                # This is the general local-save action, not just a minutes button.
                # Retry other local artifacts too, without scheduling model or learning.
                if self._deferred_import_archive(m):
                    require(self._reading_folder_ready(db, m), "无法核对本场会议文件夹", 409)
                transcript = m.get("base_files", {}).get("transcript", {})
                if m.get("transcript_archive_pending") or not self._saved_file_exists(m, transcript):
                    segments = final_segments(self, db, m, include_disputed=True)
                    transcript = self._write_original_transcript(db, m, segments)
                    if job := m.get("audio_import"):
                        job.update(transcript_path=transcript["path"], transcript_state=transcript["state"])
                    if transcript.get("state") == "saved":
                        m.pop("transcript_archive_pending", None)
                        m.pop("transcript_archive_reading_refresh", None)
            self._save(db, m)
        document_failed = document_plan and publish_document(self, principal, mid, document_plan) != "saved"
        if pending_minutes:
            if wake_recordings:
                self._notify_work("audio")
            saved = self._complete_revision_export(mid)
            self.publish_index(mid)
            require(saved, "修订已保存，纪要文件暂未写入，请检查本机目录后重试", 409)
            with self.store.read_transaction() as db:
                archived = self._meeting(db, principal, mid)
        else:
            archived = self.archive_meeting(mid)
            self._notify_work("audio", "reading")
        require(not stale_document, "会议纪要已变更，请先在正文中核对。", 409)
        require(not document_failed, "纪要已保存在 Vera，未能写入本机会议目录。请检查目录后重试。", 409)
        return archived

    def request_merged_audio(self, principal, mid):
        with self.store.transaction() as db:
            m = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, m["project_id"], {"owner"})
            require(m["state"] == "ended", "请先结束会议", 409)
            require(m.get("input_kind", "live") == "live", "导入音频会议无需合成完整音频", 409)
            require(not any(r["state"] in {"recording", "copying"} for r in m.get("recordings", [])), "请先等待录音保存完成", 409)
            playable = self._playable_live_recordings(m)
            require(len(playable) >= 2, "需要至少两条可用分轨或分段录音才能合成完整音频", 409)
            merged = dict(m.get("merged_audio") or {})
            if merged.get("state") in {"pending", "merging"}:
                return merged
            merged.pop("error", None)
            merged["state"] = "pending"
            m["merged_audio"] = merged
            self._save(db, m)
        self._notify_work("audio")
        return merged

    def _flush_pending_transcript_archive(self, mid, *, force_reading=False):
        """Recheck the enqueue decision under the same lock as the import write."""
        with self.store.transaction() as db:
            meeting = self._read_reading_meeting(db, mid)
            if not meeting:
                return False
            reading = meeting["transcript_reading"]
            if not force_reading and (reading["state"] != "pending" or time.time() <= reading["not_before"]):
                return False  # A newer edit restarted the debounce window.
            deferred = self._deferred_transcript_archive(meeting)
            reading_refresh = bool(meeting.get("transcript_archive_reading_refresh")) and meeting["state"] == "active"
            imported_reading = force_reading and self._pending_import_reading(meeting)
            if not deferred and not imported_reading:
                return False
            # An explicit open can shorten an import's debounce, but changing
            # an expired deadline would invalidate the publisher's snapshot.
            expedite = (force_reading and meeting.get("input_kind") == "audio_file"
                        and time.time() <= reading["not_before"])
            if expedite:
                reading["not_before"] = 0.0
            if deferred and reading_refresh:
                saved = self._refresh_original_in(db, meeting)
                if saved is None:
                    return False
            elif expedite:
                self._save(db, meeting)
        if deferred and not reading_refresh:
            try:
                self.archive_meeting(mid, pending="reading")  # The live HTML tail fence stays in force.
            except StageBusy:
                # File requests re-read the receipt and report "updating"
                # while the current publisher owns the persisted job.
                return False
        elif deferred:
            self._publish_original_reading_refresh(mid, original_saved=saved)
            return saved
        else:
            self.publish_transcript_reading(mid)
        return True

    @staticmethod
    def _file_stat_sig(path: Path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    def _read_meeting_file_body_in(self, db, m, member, kind, record):
        mid = m["id"]
        summary = {}
        if kind == "summary":
            self._hydrate_meeting_summary(db, m)
            summary = m.get("summary", {})
            if summary.get("has_result") and not summary.get("result"):
                raise LiveError("无法确认完整纪要，请核对已保存文件", 409)
            pending = rev_export.read_receipt(db, mid)
            if pending:
                require(m["state"] == "ended", "会议正在清理，暂不可读取待导出修订", 409)
            if pending and member["role"] != "owner":
                model = render_summary(m, [], summary["result"],
                                       overview_needs_review=summary.get("overview_needs_review", False),
                                       presentation=summary.get("presentation"))
                return {"content": "> 仅显示模型原稿，不含主持人修订。\n\n" + model,
                        "filename": Path(record["path"]).name, "state": "model_only"}
            if pending:
                saved = self._visible_summary(db, m)
                require(digest(saved) == pending["hash"], "无法确认已保存的纪要修订", 409)
                return {"content": saved, "saved_content": saved, "filename": Path(record["path"]).name, "state": "unavailable"}
        path = self.writer_for(m).path(record["path"])
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            if kind != "summary" or not summary.get("result") or member["role"] != "owner":
                raise LiveError("文件未成功保存，请检查目录权限后重试", 409) from None
            content = None
        filename = path.name
        if kind == "summary" and summary.get("result"):
            if member["role"] != "owner":
                # Never expose the owner's corrections (including old or
                # externally edited files) through the document preview.
                content = render_summary(m, [], summary["result"],
                                         overview_needs_review=summary.get("overview_needs_review", False),
                                         presentation=summary.get("presentation"))
                return {"content": "> 仅显示模型原稿，不含主持人修订。\n\n" + content,
                        "filename": filename, "state": "model_only"}
            if content is None or digest(content) != record.get("hash"):
                saved = self._visible_summary(db, m)
                expected = summary.get("visible_hash") or record.get("hash")
                require(digest(saved) == expected, "无法确认完整纪要，已保留原文件，请手动核对", 409)
                return {"content": content if content is not None else saved, "saved_content": saved,
                        "filename": filename, "path": str(path),
                        "state": "external_edit" if content is not None else "unavailable"}
            if summary.get("visible_hash") == record.get("hash"):
                return {"content": content, "filename": filename, "path": str(path), "state": record["state"]}
        # Older generated minutes recorded a segment count in the header, or
        # persisted before summary revisions were rendered into the markdown.
        # Render from the saved result only when the file still matches the archive.
        if kind == "summary" and record.get("hash") == digest(content):
            legacy_header = "\n- 转录片段：" in content
            revisions = {row["anchor"]: row["text"] for row in self._summary_revisions(db, mid)
                         if row.get("text") and not row.get("withdrawn")} if member["role"] == "owner" else {}
            if legacy_header or revisions:
                self._hydrate_meeting_summary(db, m)
                summary = m.get("summary", {})
                result = summary.get("result")
                if result is not None or (legacy_header and "\n## 讨论摘录\n" in content):
                    segments = final_segments(self, db, m) if result is None else []
                    content = render_summary(m, segments, result, summary.get("state", "local_only"),
                                             overview_needs_review=summary.get("overview_needs_review", False),
                                             presentation=summary.get("presentation"),
                                             revisions=revisions)
                    if legacy_header:
                        filename = filename.replace("03-会议纪要-本机摘录", "03-会议纪要-状态", 1)
        return {"content": content, "filename": filename, "path": str(path), "state": record["state"]}

    def _flush_deferred_for_read(self, mid, attempt):
        if not self._flush_pending_transcript_archive(mid, force_reading=True):
            # Another publisher may hold the per-meeting stage slot briefly while
            # flushing the same deferred End archive; yield before re-reading.
            time.sleep(min(0.02 * attempt, 0.1))

    def meeting_file(self, principal, mid, kind):
        require(kind in {"transcript", "summary"}, "未知会议文件", 404)
        # Never hold a read transaction across a write. A second note or a
        # concurrent /files/transcript + /files/summary read can race with an
        # in-flight deferred archive flush right after End.
        max_attempts = 6
        for attempt in range(max_attempts):
            if attempt:
                self._flush_deferred_for_read(mid, attempt)
            with self.store.read_transaction(fenced=(kind == "summary")) as db:
                m = self._meeting(db, principal, mid)
                require(m["state"] != "expired", "会议文件已清理", 409)
                if kind == "summary" and getattr(self.store,"_minutes_restore_fence",None):
                    from live.minutes_service import head, make_projection, render, draft_file
                    if self.store._acl(db, principal, m["project_id"])["role"] == "owner":
                        if draft := draft_file(self, db, m, principal["id"]):
                            return draft
                    if head(db, m):
                        owner = self.store._acl(db, principal, m["project_id"])["role"] == "owner"
                        projection = make_projection(self, db, m, principal["id"], allow_edits=owner, include_local_speakers=False)
                        require(projection["complete"] or projection.get("basis_stale"), "新版纪要依据已变化，请重新核对", 409)
                        current = m.get("base_files", {}).get("minutes_v2") or {}
                        return {"content": render(projection), "state": current.get("state", "unavailable") if owner else "model_only",
                                "basis_stale": bool(projection.get("basis_stale")),
                                "filename": Path(current.get("path", "03-会议纪要-阅读版.md")).name}
                if self._deferred_transcript_archive(m):
                    require(attempt + 1 < max_attempts, "会议文件正在按最新转写更新", 409)
                    continue
                record = m.get("base_files", {}).get(kind)
                require(record is not None, "结束会议后自动生成会议文件", 404)
                require(record.get("state") != "stale", "会议文件正在按最新转写更新", 409)
                member = self.store._acl(db, principal, m["project_id"])
                return self._read_meeting_file_body_in(db, m, member, kind, record)

    def meeting_file_summary_with_etag(self, principal, mid, *, if_none_match=None, local_document=True):
        """HTTP /files/summary handler with strong ETag + 304 and full auth/fence verification."""
        max_attempts = 6
        for attempt in range(max_attempts):
            if attempt:
                self._flush_deferred_for_read(mid, attempt)
            ver_before = self.store.sync_external_version()
            with self.store.read_transaction(fenced=True) as db:
                m = self._meeting(db, principal, mid)
                require(m["state"] != "expired", "会议文件已清理", 409)
                member = self.store._acl(db, principal, m["project_id"])
                owner = member["role"] == "owner"
                db_path = self.store._resolved_path
                files_sig = database_files_signature(db_path)
                fence = getattr(self.store, "_minutes_restore_fence", None)
                witness_token = fence.token(db) if fence is not None else None
                disk_sig = (files_sig, witness_token)

                def db_still_current():
                    if self.store.sync_external_version() != ver_before:
                        return False
                    cur_witness = fence.token(db) if fence is not None else None
                    return (database_files_signature(db_path), cur_witness) == disk_sig

                if fence is not None:
                    from live.minutes_restore import check_current
                    from live.minutes_service import head, make_projection, render, draft_file

                    if owner and (draft := draft_file(self, db, m, principal["id"])):
                        require(local_document, "纪要正文仅允许在本机查看。", 403)
                        return draft, None, False

                    h = head(db, m)
                    if h:
                        check_current(self.store, db)
                        has_run = db.execute(
                            "SELECT 1 FROM wb_minutes_run WHERE project=? AND mid=? AND run=?",
                            (m["project_id"], mid, h[0]),
                        ).fetchone() is not None
                        etag_before = (
                            '"fsum:'
                            + digest(
                                encode([
                                    self.boot_id,
                                    ver_before,
                                    disk_sig,
                                    m["project_id"],
                                    mid,
                                    principal["id"],
                                    member["role"],
                                    "v2",
                                    h[0],
                                    h[1],
                                    int(bool(self.capabilities.get("minutes_v2"))),
                                ])
                            )[:32]
                            + '"'
                        )
                        if has_run and if_none_match:
                            matched = match_if_none_match(if_none_match, etag_before)
                            if matched and db_still_current():
                                return None, matched, True
                        projection = make_projection(
                            self, db, m, principal["id"], allow_edits=owner, include_local_speakers=False
                        )
                        require(
                            projection["complete"] or projection.get("basis_stale"),
                            "新版纪要依据已变化，请重新核对",
                            409,
                        )
                        current = m.get("base_files", {}).get("minutes_v2") or {}
                        payload = {
                            "content": render(projection),
                            "state": current.get("state", "unavailable") if owner else "model_only",
                            "basis_stale": bool(projection.get("basis_stale")),
                            "filename": Path(current.get("path", "03-会议纪要-阅读版.md")).name,
                        }
                        return payload, (etag_before if db_still_current() else None), False

                if self._deferred_transcript_archive(m):
                    require(attempt + 1 < max_attempts, "会议文件正在按最新转写更新", 409)
                    continue
                record = m.get("base_files", {}).get("summary")
                require(record is not None, "结束会议后自动生成会议文件", 404)
                require(record.get("state") != "stale", "会议文件正在按最新转写更新", 409)
                pending = rev_export.read_receipt(db, mid)
                if pending:
                    require(m["state"] == "ended", "会议正在清理，暂不可读取待导出修订", 409)
                    etag_before = (
                        '"fsum:'
                        + digest(
                            encode([
                                self.boot_id,
                                ver_before,
                                disk_sig,
                                m["project_id"],
                                mid,
                                principal["id"],
                                member["role"],
                                "pending",
                                record.get("path"),
                                pending.get("hash"),
                            ])
                        )[:32]
                        + '"'
                    )
                    if if_none_match:
                        matched = match_if_none_match(if_none_match, etag_before)
                        if matched and db_still_current():
                            return None, matched, True
                    payload = self._read_meeting_file_body_in(db, m, member, "summary", record)
                    return payload, (etag_before if db_still_current() else None), False
                file_path = self.writer_for(m).path(record["path"])
                file_sig = self._file_stat_sig(file_path)
                etag_before = (
                    '"fsum:'
                    + digest(
                        encode([
                            self.boot_id,
                            ver_before,
                            disk_sig,
                            m["project_id"],
                            mid,
                            principal["id"],
                            member["role"],
                            "legacy",
                            record.get("path"),
                            record.get("hash"),
                            record.get("state"),
                            file_sig,
                        ])
                    )[:32]
                    + '"'
                )

                def legacy_still_current():
                    return db_still_current() and self._file_stat_sig(file_path) == file_sig

                if if_none_match:
                    matched = match_if_none_match(if_none_match, etag_before)
                    if matched and legacy_still_current():
                        return None, matched, True
                payload = self._read_meeting_file_body_in(db, m, member, "summary", record)
                return payload, (etag_before if legacy_still_current() else None), False
