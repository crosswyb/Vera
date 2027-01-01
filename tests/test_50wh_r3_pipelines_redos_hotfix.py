"""50WH Round-3 Group 6: P1 ended-import archive hotfix, #130 fence hardening,
schema caching, dual ReDoS elimination, glossary Trie, transcript basis caching,
detection recovery & minutes pipeline optimizations, plus 4-class harsh stress tests.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live.detection import DetectionBatch
from live.meeting_archive import _TranscriptBasisCache, final_segments
from live.minutes_pipeline import (
    Claim,
    FieldClaim,
    Quote,
    Verdict,
    bind,
    catalog,
    make_facts,
    occurrences,
    stable,
)
from live.reference_parser import _normalize_cjk_pdf_text
from live.source_reader import restrict_public_query
from live.transcript_refiner import (
    COMMON_TECH_HOTWORDS,
    _compile_glossary_plan,
    apply_deterministic_glossary_fixes,
)
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    Decisions,
    MeetingSummaryDraft,
    NewMeeting,
    NewQuestion,
    QuestionDecision,
    SourceRef,
    TranscriptCorrection,
    Utterance,
)
from live.workbench_runtime import (
    TextModel,
    _cached_contract_json_schema_text,
    _contract_json_schema_text,
)
from live.store import LiveError
from tests.workbench_search_fixture import create_app


# --- Exact reference implementations of original algorithms for differential verification ---

def _ref_normalize_cjk_pdf_text(text: str) -> str:
    normalized = "".join(
        unicodedata.normalize("NFKC", ch)
        if ("\u2f00" <= ch <= "\u2fdf" or "\uf900" <= ch <= "\ufaff")
        else ch
        for ch in text
    )
    cleaned = re.sub(r"[ \t]+\n", "\n", normalized).strip()
    return re.sub(r"(?<=[\u4e00-\u9fff])\n(?=[\u4e00-\u9fff])", "", cleaned)


_REF_PRIVATE_QUERY = re.compile(
    r'(?:内部|保密|未公开|密钥|令牌)|'
    r'\bapi_key\b|'
    r'(?:api[_ -]?key|password|passwd|secret|access[_ -]?token)\s*[:=]\s*\S+|'
    r'(?:bearer\s+[A-Za-z0-9._-]{8,}|(?:sk|pk|rk|xox[baprs])[-_][A-Za-z0-9_-]{8,}|gh[posr]_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9]{16,})|'
    r'(?:人民币|[￥¥$])\s*\d|\d[\d,.]*\s*(?:万|亿)?\s*(?:元|美元)|'
    r'\d[\d,.]*\s*(?:万|亿)(?=\s|$|中标|预算|项目|合同)|'
    r'[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)',
    re.I,
)


def _ref_glossary_fixes(text: str, glossary) -> str:
    if not text or not glossary:
        return text
    updated = text
    for term in glossary:
        if not any("a" <= c.lower() <= "z" for c in term):
            continue
        parts = re.split(r"[-_.\s]+", term)
        if len(parts) >= 2 and all(parts):
            pattern = r"(?<![A-Za-z0-9_])" + r"[\s_-]+".join(re.escape(p) for p in parts) + r"(?![A-Za-z0-9_])"
            updated = re.sub(pattern, term, updated, flags=re.IGNORECASE)
        elif len(term) >= 3:
            pattern = r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])"
            updated = re.sub(pattern, term, updated, flags=re.IGNORECASE)
    return updated


def _ref_occurrences(refs):
    groups = []
    for r in refs:
        if r["relation"] not in ("direct", "repeat", "qualified", "changes") or r["disputed"]:
            continue
        equivalent = False
        for old in groups:
            if old["segment_id"] == r["segment_id"]:
                equivalent = True
                break
            if old.get("epoch") != r.get("epoch") or old["source"] == r["source"]:
                continue
            points = [old["start_ms"], old["end_ms"], r["start_ms"], r["end_ms"]]
            if any(p is None for p in points):
                continue
            a, b, c, d = points
            if min(b, d) > max(a, c) and old["quote"].strip() == r["quote"].strip():
                equivalent = True
                break
        if not equivalent:
            groups.append(r)
    return len(groups)


class P1EndedImportArchiveHotfixTests(unittest.TestCase):
    """Target 1: Ended audio_file meetings MUST run full archive_meeting(mid) on tail revision."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-p1-import-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "model_enabled": True,
                    "search_enabled": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        seed = self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate(seed["members"][0]["token"])
        self.agent = self.wb.store.authenticate(seed["members"][-1]["token"])
        self.agent_headers = {"Authorization": "Bearer " + seed["members"][-1]["token"]}
        self.client = self.app.test_client()

    def _create_completed_import(self, title="合成音频导入会"):
        m = self.wb.create(self.owner, NewMeeting(title=title, input_kind="audio_file"))
        mid = m["id"]
        audio = b"synthetic audio payload:" + mid.encode("ascii")
        resp = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-import",
            headers=self.agent_headers,
            json={
                "import_id": "import",
                "file_name": "sample.wav",
                "duration_ms": 2000,
                "bytes": len(audio),
                "audio_digest": hashlib.sha256(audio).hexdigest(),
            },
        )
        self.assertEqual(200, resp.status_code, resp.get_json())
        imported = self.wb.snapshot(self.owner, mid, flush_archive=False)["meeting"]["audio_import"]
        (self.root / "meetings" / imported["original_path"]).write_bytes(audio)
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="import",
                stream_id="file-import",
                seq=1,
                type="transcript.final",
                source="file",
                segment_id="s1",
                revision=1,
                audio_start_ms=0,
                audio_end_ms=2000,
                text="导入音频第一句初始转写内容。",
                occurred_at="2026-12-26T01:00:00Z",
            ),
        )
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="import",
                stream_id="file-import",
                seq=2,
                type="audio.recording",
                source="file",
                state="saved",
                frames_received=32000,
                audio_end_ms=2000,
                occurred_at="2026-12-26T01:00:02Z",
            ),
        )
        fin = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-import/finish",
            headers=self.agent_headers,
            json={"import_id": "import", "state": "completed"},
        )
        self.assertEqual(200, fin.status_code, fin.get_json())
        return mid

    def test_ended_imported_meeting_tail_revision_runs_full_archive_via_due_worker(self):
        mid = self._create_completed_import("已结束导入会定时刷新")
        # Add an active manual note before ending so a tail revision can arrive post-end.
        self.wb.utterance(self.owner, mid, Utterance(segment_id="note-1", revision=1, text="会前补充说明。"))
        self.wb.control(self.owner, mid, "end")

        # Complete an initial V1 summary so we can verify latest_fingerprint, basis_stale,
        # status/FTS sync, and business_memory.schedule after tail edit.
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        orig_fp = work["fingerprint"]
        seg0 = work["segments"][0]
        self.wb.finish_summary(
            self.agent,
            work,
            {
                "overview": "初始导入总结。",
                "topics": [{"text": "初始讨论。", "source_refs": [{"segment_id": seg0["id"], "revision": seg0["revision"]}]}],
                "decisions": [],
                "actions": [],
                "open_questions": [],
            },
        )

        # Tail revision arrives AFTER the imported meeting has ended (transcript_archive_reading_refresh == False).
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(
                segment_id="note-1",
                revision=2,
                text="导入音频补充已修正并新增独特词条星云九号。",
            ),
        )
        with self.wb.store.read_transaction() as db:
            raw_before = self.wb.store._get(db, "wb_meeting", mid)
        self.assertTrue(raw_before.get("transcript_archive_pending"))
        self.assertIs(raw_before.get("transcript_archive_reading_refresh"), False)

        # Advance time past debounce window and trigger background due flush.
        future = time.time() + 120
        with (
            patch("time.time", return_value=future),
            patch.object(self.wb, "archive_meeting", wraps=self.wb.archive_meeting) as spy_archive,
            patch.object(self.wb.business_memory, "schedule", wraps=self.wb.business_memory.schedule) as spy_bm,
        ):
            ran = self.wb.publish_due_transcript_readings()
        self.assertTrue(ran)
        self.assertEqual(1, spy_archive.call_count, "Ended imported meeting MUST call full archive_meeting(mid)")
        self.assertEqual(1, spy_bm.call_count, "Full archive_meeting MUST schedule business_memory")

        with self.wb.store.read_transaction() as db:
            raw_after = self.wb.store._get(db, "wb_meeting", mid)
        self.assertFalse(raw_after.get("transcript_archive_pending"))
        self.assertNotIn("transcript_archive_reading_refresh", raw_after)
        self.assertNotEqual(orig_fp, raw_after["summary"]["latest_fingerprint"])
        self.assertTrue(raw_after["summary"]["basis_stale"])

        # FTS index must be synchronized with the revised tail token (CJK bigrams).
        with self.wb.store.read_transaction() as db:
            dirty = db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1").fetchone()[0]
            self.assertEqual(0, dirty)
            fts_hit = db.execute(
                "SELECT seg_key FROM wb_segment_fts WHERE mid=? AND tokens MATCH '星云 云九 九号'", (mid,)
            ).fetchall()
            self.assertTrue(fts_hit)

    def test_ended_imported_meeting_forced_flush_and_active_import_still_lightweight(self):
        # Part A: Ended imported meeting with immediate read (force_reading=True) runs full archive.
        mid_ended = self._create_completed_import("已结束导入会强制刷新")
        self.wb.utterance(self.owner, mid_ended, Utterance(segment_id="note-2", revision=1, text="会中暂定方案。"))
        self.wb.control(self.owner, mid_ended, "end")
        # Reset summary to local_only so tail revision proves 03-会议纪要-状态 & auto-queue.
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid_ended)
            m["summary"] = {"state": "local_only", "fingerprint": "old-fp", "generation": 1}
            self.wb._save(db, m)
        self.wb.utterance(
            self.owner,
            mid_ended,
            Utterance(segment_id="note-2", revision=2, text="结束后尾修订补记一条关键决定。"),
        )
        with patch.object(self.wb, "archive_meeting", wraps=self.wb.archive_meeting) as spy_archive:
            tr = self.wb.meeting_file(self.owner, mid_ended, "transcript")
        self.assertIn("结束后尾修订补记一条关键决定", tr["content"])
        self.assertEqual(1, spy_archive.call_count)
        ended_meeting = self.wb.snapshot(self.owner, mid_ended, flush_archive=False)["meeting"]
        self.assertEqual("local_only", ended_meeting["summary"]["state"])
        self.assertEqual("ready", ended_meeting["transcript_reading"]["state"])
        self.assertEqual("saved", ended_meeting["base_files"]["summary"]["state"])

        # Part B: Active completed audio import still uses lightweight reading refresh (NO archive_meeting).
        mid_active = self._create_completed_import("活跃导入会轻量刷新")
        self.wb.utterance(self.owner, mid_active, Utterance(text="活跃态补记一句。"))
        with self.wb.store.read_transaction() as db:
            active_before = self.wb.store._get(db, "wb_meeting", mid_active)
        self.assertIs(active_before.get("transcript_archive_reading_refresh"), True)
        with patch.object(self.wb, "archive_meeting", wraps=self.wb.archive_meeting) as spy_archive_active:
            tr_active = self.wb.meeting_file(self.owner, mid_active, "transcript")
        self.assertIn("活跃态补记一句", tr_active["content"])
        self.assertEqual(0, spy_archive_active.call_count)

    def _ended_import_with_pending_edit(self):
        mid = self._create_completed_import()
        self.wb.utterance(self.owner, mid, Utterance(segment_id="tail", revision=1, text="导入原句。"))
        ended = self.wb.control(self.owner, mid, "end")
        folder = self.root / "meetings" / ended["directory"]
        self.assertTrue((folder / "02-全量转录.md").is_file())
        self.wb.utterance(self.owner, mid, Utterance(segment_id="tail", revision=2, text="修订后星云九号。"))
        return mid, folder

    def _assert_archive_blocked(self, mid):
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
        self.assertTrue(meeting.get("transcript_archive_pending"))
        self.assertEqual("save_failed", meeting["transcript_reading"]["state"])
        self.assertEqual("original", meeting["transcript_reading"]["failure"])
        self.assertNotEqual("saved", meeting["base_files"]["transcript"]["state"])
        self.assertNotEqual("saved", meeting["audio_import"]["transcript_state"])

    def _assert_archive_recovered(self, mid, folder):
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            self.assertFalse(meeting.get("transcript_archive_pending"))
            self.assertEqual("ready", meeting["transcript_reading"]["state"])
            self.assertEqual("saved", meeting["audio_import"]["transcript_state"])
            self.assertTrue(db.execute(
                "SELECT 1 FROM wb_segment_fts WHERE mid=? AND tokens MATCH '星云 云九 九号'", (mid,)
            ).fetchone())
        self.assertIn("修订后星云九号", (self.root / "meetings" / meeting["audio_import"]["transcript_path"]).read_text())
        self.assertIn("修订后星云九号", (folder / meeting["transcript_reading"]["last_saved"]["filename"]).read_text())

    def test_ended_import_moved_folder_not_recreated_by_due_worker_or_recovery(self):
        mid, folder = self._ended_import_with_pending_edit()
        moved = folder.with_name(folder.name + "-moved")
        folder.rename(moved)
        with patch("time.time", return_value=time.time() + 120):
            self.assertTrue(self.wb.publish_due_transcript_readings())
            self.assertFalse(folder.exists())
            self._assert_archive_blocked(mid)
            self.wb.recover()
            self.assertFalse(folder.exists())
            moved.rename(folder)
            self.wb.recover()
            self._assert_archive_recovered(mid, folder)

    def test_ended_import_late_flush_does_not_replay_completed_archive(self):
        mid, folder = self._ended_import_with_pending_edit()
        archive = self.wb.archive_meeting

        def another_reader_won(*args, **kwargs):
            archive(*args, **kwargs)
            folder.rename(folder.with_name(folder.name + "-moved"))
            return archive(*args, **kwargs)

        with patch.object(self.wb, "archive_meeting", side_effect=another_reader_won):
            self.wb._flush_pending_transcript_archive(mid, force_reading=True)
        self.assertFalse(folder.exists())

    def test_ended_import_interrupted_after_end_recovers_full_archive(self):
        mid = self._create_completed_import()
        self.wb.utterance(self.owner, mid, Utterance(text="修订后星云九号。"))
        with patch.object(self.wb, "archive_meeting", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.wb.control(self.owner, mid, "end")
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            self.assertEqual("ended", meeting["state"])
            self.assertTrue(meeting["transcript_archive_pending"])
            self.assertIs(meeting["transcript_archive_reading_refresh"], False)
        with patch("time.time", return_value=time.time() + 120):
            self.wb.recover()
        self._assert_archive_recovered(mid, self.root / "meetings" / meeting["directory"])

    def test_ended_import_shared_folder_blocks_forced_read_then_retries_full_archive(self):
        mid, folder = self._ended_import_with_pending_edit()
        other = self.wb.create(self.owner, NewMeeting(title="合成重叠目录"))["id"]
        with self.wb.store.transaction() as db:
            duplicate = self.wb.store._get(db, "wb_meeting", other)
            previous = duplicate["directory"]
            duplicate["directory"] = folder.name
            self.wb._save(db, duplicate)
        before = {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}
        with self.assertRaises(LiveError) as exc:
            self.wb.meeting_file(self.owner, mid, "transcript")
        self.assertEqual(409, exc.exception.status)
        self._assert_archive_blocked(mid)
        self.assertEqual(before, {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()})
        with self.wb.store.transaction() as db:
            duplicate["directory"] = previous
            self.wb._save(db, duplicate)
        self.assertIn("修订后星云九号", self.wb.meeting_file(self.owner, mid, "transcript")["content"])
        self._assert_archive_recovered(mid, folder)

    def test_ended_import_original_io_failure_does_not_serve_old_file(self):
        mid, folder = self._ended_import_with_pending_edit()
        original = folder / "02-全量转录.md"
        previous = original.read_bytes()
        read_bytes = Path.read_bytes

        def fail_original_hash(path):
            if path == original:
                raise OSError("synthetic read failure")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", fail_original_hash), self.assertRaises(LiveError) as exc:
            self.wb.meeting_file(self.owner, mid, "transcript")
        self.assertEqual(409, exc.exception.status)
        self._assert_archive_blocked(mid)
        self.wb.retry_original_for_reading(self.owner, mid)
        self._assert_archive_recovered(mid, folder)
        self.assertEqual(previous, original.read_bytes())


class StorageFenceHardeningTests(unittest.TestCase):
    """Target 2: storage() reads wb_local_material_maintenance under fenced=True and fails closed 409."""

    def test_storage_fails_closed_409_in_quarantine_never_returns_stale_false(self):
        with tempfile.TemporaryDirectory(prefix="vera-50wh-storage-fence-") as tmp:
            root = Path(tmp).resolve()
            db_path = root / "state.sqlite3"
            app = create_app(
                db_path,
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            client = app.test_client()
            headers = {"Authorization": "Bearer " + seed["members"][0]["token"]}

            # Healthy call returns 200.
            ok_resp = client.get("/live/v2/storage", headers=headers)
            self.assertEqual(200, ok_resp.status_code, ok_resp.json)
            self.assertFalse(ok_resp.json["attachment_index_maintenance_pending"])

            # Mutate wb_local_material_maintenance externally without advancing authority witness.
            raw = sqlite3.connect(db_path)
            try:
                raw.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
                raw.commit()
            finally:
                raw.close()

            # Direct method and HTTP route MUST fail closed with 409 instead of returning stale False.
            with self.assertRaises(LiveError) as ctx:
                wb.storage(owner)
            self.assertEqual(409, ctx.exception.status)
            denied_resp = client.get("/live/v2/storage", headers=headers)
            self.assertEqual(409, denied_resp.status_code, denied_resp.json)


class SchemaCacheTests(unittest.TestCase):
    """Target 3: TextModel._structured & decisions JSON Schema LRU cache."""

    def test_schema_cache_hit_equivalence_and_unhashable_fallback(self):
        _cached_contract_json_schema_text.cache_clear()
        expected_dec = json.dumps(Decisions.model_json_schema(), ensure_ascii=False)
        expected_sum = json.dumps(MeetingSummaryDraft.model_json_schema(), ensure_ascii=False)

        with patch.object(Decisions, "model_json_schema", wraps=Decisions.model_json_schema) as spy_dec:
            for _ in range(100):
                self.assertEqual(expected_dec, _contract_json_schema_text(Decisions))
            self.assertEqual(1, spy_dec.call_count)

        with patch.object(
            MeetingSummaryDraft, "model_json_schema", wraps=MeetingSummaryDraft.model_json_schema
        ) as spy_sum:
            for _ in range(100):
                self.assertEqual(expected_sum, _contract_json_schema_text(MeetingSummaryDraft))
            self.assertEqual(1, spy_sum.call_count)

        # Unhashable dynamic object safely falls back without caching.
        class _UnhashableContract:
            __hash__ = None

            def model_json_schema(self):
                return {"type": "object", "title": "DynamicSynthetic"}

        dyn = _UnhashableContract()
        self.assertEqual('{"type": "object", "title": "DynamicSynthetic"}', _contract_json_schema_text(dyn))

        # Verify TextModel._structured uses cached schema without calling model_json_schema again.
        captured_systems = []

        class _DummyModel(TextModel):
            def __init__(self):
                pass

            def _usage_scope(self, *_a, **_kw):
                from contextlib import nullcontext
                return nullcontext()

            def call(self, system, content, **_kw):
                captured_systems.append(system)
                return {"actions": []}

        dummy = _DummyModel()
        with patch.object(Decisions, "model_json_schema", side_effect=AssertionError("must hit schema cache")):
            res = dummy._structured("SYS", {"x": 1}, Decisions)
            self.assertEqual([], res.actions)
            self.assertIn(expected_dec, captured_systems[-1])


class DualRedosAndGlossaryEquivalenceTests(unittest.TestCase):
    """Targets 4, 5, 6: PDF normalization, _PRIVATE_QUERY ReDoS, and Glossary Trie."""

    def test_target4_pdf_cjk_normalization_equivalence_and_40k_redos(self):
        # Exhaustive verification of all 736 Kangxi + CJK Compatibility codepoints.
        all_736 = "".join(chr(cp) for cp in (*range(0x2F00, 0x2FE0), *range(0xF900, 0xFB00)))
        self.assertEqual(_ref_normalize_cjk_pdf_text(all_736), _normalize_cjk_pdf_text(all_736))

        cases = [
            "",
            "   \t  ",
            "纯单行文本没有换行符   ",
            "第一行   \t \n第二行\n第三行",
            "中\n文\n断\n行",
            "中 \t \n文",
            "English\nLine\n中文\nA\n中文",
            "\u2f00\n\uf900   \n  \u2fdf\t\n\ufaff",
            "abc \r\n中文\n测试",
            "abc\u00a0 \n中\n文",
        ]
        for text in cases:
            with self.subTest(text=repr(text)):
                self.assertEqual(_ref_normalize_cjk_pdf_text(text), _normalize_cjk_pdf_text(text))

        # Harsh 40,000-space PDF wide table must run linearly (< 100ms) and remain exact.
        adv_no_nl = "宽表" + (" " * 40000) + "尾列"
        t0 = time.perf_counter()
        out_no_nl = _normalize_cjk_pdf_text(adv_no_nl)
        self.assertLess(time.perf_counter() - t0, 0.1)
        self.assertEqual(adv_no_nl, out_no_nl)

        adv_with_nl = "表头" + (" " * 40000) + "A\n中  \t\n文\u2f00\n\uf900"
        t0 = time.perf_counter()
        out_nl = _normalize_cjk_pdf_text(adv_with_nl)
        self.assertLess(time.perf_counter() - t0, 0.1)
        self.assertEqual("表头" + (" " * 40000) + "A\n中文一豈", out_nl)

    def test_target5_private_query_42_boundaries_and_40k_adversarial_redos(self):
        cases = [
            # Keywords
            ("查看内部资料", True),
            ("保密协议条款", True),
            ("未公开测试版本", True),
            ("请提供密钥", True),
            ("访问令牌说明", True),
            ("how to pass api_key", True),
            ("API_KEY docs", True),
            ("my_api_key_helper", False),
            # Secret assignments
            ("api-key: abc123", True),
            ("api key = value", True),
            ("password:secret", True),
            ("PASSWD = 1234", True),
            ("secret: top", True),
            ("access_token=xyz", True),
            ("access-token : tok", True),
            ("password:   ", False),
            ("secret documentation", False),
            # Tokens
            ("bearer abcd1234", True),
            ("BEARER   AbCd1234.xy-z", True),
            ("bearer short", False),
            ("sk-12345678", True),
            ("pk_abcdefgh", True),
            ("rk-abcdefgh", True),
            ("xoxb-12345678", True),
            ("ghp_0123456789abcdef", True),
            ("AIza0123456789abcdef", True),
            ("sk-short", False),
            # Currency prefixes & numeric amounts
            ("人民币 500", True),
            ("￥120", True),
            ("¥0", True),
            ("$99", True),
            ("人民币汇率趋势", False),
            ("100元", True),
            ("1,234.56万元", True),
            ("50 亿 美元", True),
            (",123元", True),
            ("..,.5,.元", True),
            ("100万", True),
            ("100万 以上", True),
            ("100万中标", True),
            ("100万预算", True),
            ("100万项目", True),
            ("100万合同", True),
            ("100万人次", False),
            ("100万字语料", False),
            (",,,元", False),
            # Emails (RFC-2606 example/invalid domains + dynamically joined 2-char TLD)
            ("user@example.com", True),
            ("First.Last+tag@sub.fixture.EXAMPLE", True),
            ("user" + "@" + "sub.fixture." + "CO", True),
            ("测试@fixture.invalid", True),
            ("user@localhost", False),
            ("user@example.c", False),
            ("@example.com", False),
            ("user@.com", False),
            # Mobile numbers
            ("联系 13800138000", True),
            ("19912345678", True),
            ("013800138000", False),
            ("138001380001", False),
            ("12800138000", False),
            # Clean technical public queries
            ("Qwen3 ASR streaming benchmark 2026", False),
            ("PostgreSQL pgvector HNSW index tuning", False),
        ]
        self.assertGreaterEqual(len(cases), 42)
        for query, expected in cases:
            with self.subTest(query=query):
                ref = bool(_REF_PRIVATE_QUERY.search(query))
                got = restrict_public_query(query)
                self.assertEqual(expected, ref, f"test expectation mismatch for {query!r}")
                self.assertEqual(ref, got, f"divergence on {query!r}")

        # Harsh 40,000-character ReDoS inputs (with and without trigger chars) must stay linear (< 100ms).
        adversarial = [
            ("1" * 40000 + "x", False),
            ("1" * 40000 + "x元", False),
            ("1" + (" " * 40000) + "x元", False),
            ("1,2," * 10000 + "x万", False),
            (",." * 20000 + "x元", False),
            ("a" * 40000, False),
            ("a" * 20000 + "@" + "b." * 10000 + "1", False),
            (("a@" + "b." * 100) * 150 + "1", False),
            ("password" + (" " * 40000) + "x", False),
            ("$" + (" " * 40000) + "x", False),
            ("1" * 40000 + "万元", True),
            ("a" * 20000 + "@sub.fixture.example", True),
        ]
        for query, expected in adversarial:
            t0 = time.perf_counter()
            got = restrict_public_query(query)
            elapsed = time.perf_counter() - t0
            self.assertEqual(expected, got)
            self.assertLess(elapsed, 0.1, f"ReDoS regression: took {elapsed:.3f}s on len={len(query)}")

    def test_target6_glossary_trie_overlap_chains_unicode_and_low_cache(self):
        glossaries = [
            list(COMMON_TECH_HOTWORDS),
            list(COMMON_TECH_HOTWORDS) + [f"CustomTerm_{i}" for i in range(40)],
            ["A B", "B C"],
            ["B C", "A B"],
            ["A_B", "B_C"],
            ["Fun-asr", "ASR"],
            ["ASR", "Fun-asr"],
            ["api-v2", "API"],
            ["API", "api-v2"],
            ["API", "API Key"],
            ["API Key", "API"],
            ["Node.js", "node_js"],
            ["node_js", "Node.js"],
            ["rag", "RAG"],
            ["a-a-b", "a-c"],
            ["a-b-a", "c-d"],
            ["C++", "DeepSeek", "千问4 Max", "_foo", "bar_"],
            ["kelvin", "skill", "index", "item"],
            ["raw_content", "fun-asr-realtime", "Go", "H20"],
        ]
        sentences = [
            "",
            "今天讨论工艺参数与排期，完全没有英文词条。",
            "请打开 fun asr 和 raw content 以及 deepseek。",
            "a b c 和 a b c d 以及 a_b c",
            "api-v2 和 api key 与 API_v2 和 foo_api_key",
            "node js 对比 node.js 与 node_js",
            "a a a b 和 a b a b a 和 a a c",
            "c++ 配合 deepseek 和 千问4 max 以及 _foo 和 bar_",
            "foo_raw_content 和 raw_content_v2 不应被部分替换",
            "fun\t-\nasr  realtime 与 raw\u00a0content",
            "Kelvin 和 ſkill 和 İndex 和 ıtem",  # Python 3.12 non-ASCII IGNORECASE fold chars
            "customterm 7 和 customterm-39 与 pgvector",
        ]
        for g in glossaries:
            for s in sentences:
                with self.subTest(glossary=g[:4], text=s):
                    self.assertEqual(
                        _ref_glossary_fixes(s, g),
                        apply_deterministic_glossary_fixes(s, g),
                    )

        # Generator (non-tuple) input works cleanly.
        gen = (t for t in ("DeepSeek", "raw_content"))
        self.assertEqual(
            "使用 DeepSeek 处理 raw_content",
            apply_deterministic_glossary_fixes("使用 deepseek 处理 raw content", gen),
        )

        # Low-cache constrained device: exceed maxsize=64 LRU entries cleanly.
        _compile_glossary_plan.cache_clear()
        for i in range(90):
            g = (f"TermAlpha_{i}", f"TermBeta_{i}")
            out = apply_deterministic_glossary_fixes(f"call termalpha {i} now", g)
            self.assertEqual(f"call TermAlpha_{i} now", out)
        self.assertLessEqual(_compile_glossary_plan.cache_info().currsize, 64)


class LongMeetingCachingAndHarshConditionsTests(unittest.TestCase):
    """Targets 7 & 8 + 4 classes of harsh conditions:
    1. 5,000-segment long meeting
    2. Slow model callback concurrency
    3. Low-cache constrained device
    4. Mid-flight edit / retraction / cancellation / external DB mutation / rollback block
    """

    def _build_5000_seg_workbench(self, root: Path, *, minutes_v2: bool = True):
        app = create_app(
            root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "model_enabled": True,
                    "search_enabled": True,
                    "minutes_v2": minutes_v2,
                    "claim_audit_enabled": True,
                    "model_request_limit": 500,
                },
            },
        )
        wb = app.extensions["workbench"]
        seed = wb.store.seed(fixture=True)
        owner = wb.store.authenticate(seed["members"][0]["token"])
        agent = wb.store.authenticate(seed["members"][-1]["token"])
        m = wb.create(owner, NewMeeting(title="五千句长会合成压测"))
        mid = m["id"]
        now = time.time()
        with wb.store.transaction() as db:
            meeting = wb.store._get(db, "wb_meeting", mid)
            for i in range(1, 5001):
                wb.store._put(
                    db,
                    "wb_segment",
                    f"{mid}:s{i}",
                    {
                        "id": f"s{i}",
                        "meeting_id": mid,
                        "revision": 1,
                        "event_seq": i,
                        "type": "transcript.final",
                        "source": "microphone",
                        "capture_epoch": "e1",
                        "text": f"合成第{i}句发言，用于验证五千句长会议缓存与失效边界。",
                        "audio_start_ms": i * 1000,
                        "audio_end_ms": i * 1000 + 800,
                        "occurred_at": now + i,
                        "received_at": now + i,
                    },
                )
            meeting["semantic_seq"] = 5000
            wb.store._put(db, "wb_meeting", mid, meeting)
        return app, wb, owner, agent, mid

    def test_target7_5000_segments_cache_hit_single_seg_invalidation_external_write_and_concurrency(self):
        with tempfile.TemporaryDirectory(prefix="vera-50wh-csw-5k-") as tmp:
            root = Path(tmp).resolve()
            _app, wb, owner, agent, mid = self._build_5000_seg_workbench(root, minutes_v2=True)
            self.addCleanup(wb.store.close)
            wb.control(owner, mid, "end")
            work = wb.summary_work(agent)
            self.assertIsNotNone(work)
            self.assertTrue(work.get("minutes_v2_requested"))

            # 1) Cache hit across 15 full 3-step cycles (45 calls) even though dispatch writes wb_meeting.
            with patch("live.meeting_archive.final_segments", wraps=final_segments) as spy_fs:
                for _ in range(15):
                    wb.check_summary_work(agent, work)
                    wb.check_summary_work(agent, work, dispatch="unknown", model="deepseek", request_phase="extract")
                    wb.check_summary_work(agent, work, dispatch="dispatched", model="deepseek", request_phase="extract")
                self.assertEqual(1, spy_fs.call_count, "Must compute final_segments ONCE across 45 checks")

            # 2) Low-cache constrained device: shrink cache to maxsize=1 and verify clean recompute.
            wb.store._transcript_basis_cache = _TranscriptBasisCache(maxsize=1)
            wb.check_summary_work(agent, work)
            wb.store._transcript_basis_cache.clear()
            wb.check_summary_work(agent, work)

            # 3) Slow model callback concurrency: thread A waits in slow callback while thread B edits segment s2500.
            entered_callback = threading.Event()
            release_callback = threading.Event()
            worker_error = []

            def slow_model_worker():
                try:
                    wb.check_summary_work(agent, work)  # warm hit before slow network wait
                    entered_callback.set()
                    release_callback.wait(timeout=5.0)
                    # After slow wait, segment s2500 has been mutated -> MUST immediately block 409!
                    wb.check_summary_work(agent, work, dispatch="unknown", model="deepseek", request_phase="review")
                except LiveError as exc:
                    worker_error.append(exc)

            t = threading.Thread(target=slow_model_worker)
            t.start()
            self.assertTrue(entered_callback.wait(timeout=5.0))
            # Mutate a single segment in the middle of the 5,000-segment meeting (in-process).
            with wb.store.transaction() as db:
                seg = wb.store._get(db, "wb_segment", f"{mid}:s2500")
                seg["text"] = "第2500句被中途修订后的文本。"
                seg["revision"] = 2
                wb.store._put(db, "wb_segment", f"{mid}:s2500", seg)
            release_callback.set()
            t.join(timeout=5.0)
            self.assertEqual(1, len(worker_error))
            self.assertEqual(409, worker_error[0].status)

            # 4) Out-of-process external SQLite write MUST invalidate cache immediately (even without in-process tx).
            # Re-queue claim_audit on the updated 5,000 segments after step 3 mutated s2500.
            with wb.store.transaction() as db:
                mm = wb.store._get(db, "wb_meeting", mid)
                mm["summary"]["state"] = "completed"
                mm.pop("claim_audit", None)
                wb.store._put(db, "wb_meeting", mid, mm)
            wb.run_claim_audit(owner, mid)
            cwork = wb.claim_audit_work(agent)
            self.assertIsNotNone(cwork)
            with patch("live.meeting_archive.final_segments", wraps=final_segments) as spy_ca:
                for _ in range(10):
                    wb.check_claim_audit_work(agent, cwork)
                    wb.check_claim_audit_work(agent, cwork, dispatch="unknown")
                self.assertEqual(1, spy_ca.call_count)

            # Raw external connection updates segment s4999 directly on disk.
            ext = sqlite3.connect(root / "state.sqlite3")
            try:
                raw_row = ext.execute(
                    "SELECT data FROM records WHERE kind='wb_segment' AND id=?", (f"{mid}:s4999",)
                ).fetchone()[0]
                seg_obj = json.loads(raw_row)
                seg_obj["text"] = "跨进程外部直改第4999句。"
                ext.execute(
                    "UPDATE records SET data=? WHERE kind='wb_segment' AND id=?",
                    (json.dumps(seg_obj, ensure_ascii=False), f"{mid}:s4999"),
                )
                ext.commit()
            finally:
                ext.close()

            with self.assertRaises(LiveError) as ctx_ext:
                wb.check_claim_audit_work(agent, cwork)
            self.assertEqual(409, ctx_ext.exception.status)

            # 5) V2 read-only precheck (dispatch=None) MUST fail closed 409 on DB rollback/quarantine.
            raw_q = sqlite3.connect(root / "state.sqlite3")
            try:
                raw_q.execute("UPDATE wb_minutes_witness SET token='stale-rolled-back-token' WHERE singleton=1")
                raw_q.commit()
            finally:
                raw_q.close()
            with self.assertRaises(LiveError) as ctx_quarantine:
                wb.check_summary_work(agent, work)
            self.assertEqual(409, ctx_quarantine.exception.status)

    def test_target7_v1_owner_term_corrections_and_card_inputs_still_enforced_on_cache_hit(self):
        with tempfile.TemporaryDirectory(prefix="vera-50wh-v1-hints-") as tmp:
            root = Path(tmp).resolve()
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "model_enabled": True, "search_enabled": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            agent = wb.store.authenticate(seed["members"][-1]["token"])
            m = wb.create(owner, NewMeeting(title="V1术语更正校验会"))
            mid = m["id"]
            wb.utterance(owner, mid, Utterance(text="我们讨论核心术语 Alpha 的定义。", segment_id="s1"))
            q = wb.question(owner, mid, NewQuestion(title="旧术语名", public_query="alpha definition"))
            wb.control(owner, mid, "end")
            work = wb.summary_work(agent)
            self.assertIsNotNone(work)
            self.assertFalse(work.get("minutes_v2_requested"))
            # Warm cache hit first.
            wb.check_summary_work(agent, work)
            wb.check_summary_work(agent, work, dispatch="unknown", model="deepseek", request_phase="extract")

            # Add an owner-confirmed term correction WITHOUT modifying wb_segment!
            seg_id = work["segments"][0]["id"]
            with wb.store.transaction() as db:
                q_row = wb.store._get(db, "wb_question", q["id"])
                q_row["source_refs"] = [{"segment_id": seg_id, "revision": 1}]
                q_row["summary_term_correction"] = {
                    "enabled": True,
                    "version": q_row["version"],
                    "from_title": "旧术语名",
                    "confirmed_title": "确认术语名",
                }
                wb.store._put(db, "wb_question", q["id"], q_row)

            # Even though transcript fingerprint cache hits, V1 summary_reference_changed MUST block 409!
            with self.assertRaises(LiveError) as ctx:
                wb.check_summary_work(agent, work)
            self.assertEqual(409, ctx.exception.status)
            self.assertEqual("summary_reference_changed", ctx.exception.details.get("code"))

    def test_target8_detection_recovery_scoped_fetch_older_context_and_hoisted_actions(self):
        with tempfile.TemporaryDirectory(prefix="vera-50wh-detrec-5k-") as tmp:
            root = Path(tmp).resolve()
            _app, wb, owner, agent, mid = self._build_5000_seg_workbench(root, minutes_v2=False)
            self.addCleanup(wb.store.close)
            now = time.time()

            # Family spans s4990..s4992; sibling correction cites s4990 PLUS an earlier context segment s100 (< first_event)!
            with wb.store.transaction() as db:
                scan_task = {
                    "id": "det-scan-0",
                    "meeting_id": mid,
                    "kind": "scan",
                    "family": "fam-scope",
                    "bounded_context": True,
                    "source_refs": [{"segment_id": "s4990", "revision": 1}],
                    "context_refs": [
                        {"segment_id": "s100", "revision": 1},
                        {"segment_id": "s4990", "revision": 1},
                    ],
                    "proposal": None,
                    "issues": [{"field": "actions", "code": "scan_incomplete"}],
                    "state": "needs_review",
                    "attempts": 1,
                    "max_attempts": 1,
                    "created_at": now,
                    "updated_at": now,
                    "next_at": 0,
                    "lease": None,
                }
                corr_with_older = {
                    "id": "det-corr-older",
                    "meeting_id": mid,
                    "kind": "correction",
                    "family": "fam-scope",
                    "bounded_context": True,
                    "source_refs": [{"segment_id": "s4990", "revision": 1}],
                    "context_refs": [
                        {"segment_id": "s100", "revision": 1},
                        {"segment_id": "s4990", "revision": 1},
                    ],
                    "proposal": {
                        "kind": "candidate",
                        "title": "依赖前文背景的问题",
                        "evidence_need": "internal",
                        "source_refs": [
                            {"segment_id": "s100", "revision": 1},
                            {"segment_id": "s4990", "revision": 1},
                        ],
                        "grounding_quote": "合成第4990句发言",
                    },
                    "issues": [{"field": "grounding_quote", "code": "invalid"}],
                    "state": "needs_review",
                    "attempts": 1,
                    "max_attempts": 1,
                    "created_at": now,
                    "updated_at": now,
                    "next_at": 0,
                    "lease": None,
                }
                wb.store._put(db, "wb_detection_task", scan_task["id"], scan_task)
                wb.store._put(db, "wb_detection_task", corr_with_older["id"], corr_with_older)

            orig_items = wb._items
            seg_full_scans = []

            def guard_items(db, kind, m_id):
                if kind == "wb_segment":
                    seg_full_scans.append(m_id)
                return orig_items(db, kind, m_id)

            with patch.object(wb, "_items", side_effect=guard_items):
                wb.dismiss_detection_task(owner, mid, "det-scan-0")

            self.assertEqual([], seg_full_scans, "dismiss_detection_task MUST NOT full-scan wb_segment")
            with wb.store.read_transaction() as db:
                corr_after = wb.store._get(db, "wb_detection_task", "det-corr-older")
            # Because s100 is strictly older than first_event (s4990), new_refs = {s4990} <= dismissed_refs -> superseded!
            self.assertEqual("superseded", corr_after["state"])
            self.assertEqual("det-scan-0", corr_after["superseded_by"])

            # Now test commit_detection hoisting wb_detection_action & detecting within-batch duplicate span.
            with wb.store.transaction() as db:
                scan_active = {
                    "id": "det-scan-run",
                    "meeting_id": mid,
                    "kind": "scan",
                    "family": "fam-commit",
                    "bounded_context": True,
                    "source_refs": [{"segment_id": "s4995", "revision": 1}],
                    "context_refs": [{"segment_id": "s4995", "revision": 1}],
                    "proposal": None,
                    "issues": [],
                    "state": "pending",
                    "attempts": 0,
                    "max_attempts": 2,
                    "created_at": now,
                    "updated_at": now,
                    "next_at": 0,
                    "lease": None,
                }
                wb.store._put(db, "wb_detection_task", scan_active["id"], scan_active)

            rwork = wb.detection_recovery_work(agent)
            self.assertIsNotNone(rwork)
            action_reads = []

            def count_action_items(db, kind, m_id):
                if kind == "wb_detection_action":
                    action_reads.append(m_id)
                if kind == "wb_segment":
                    seg_full_scans.append(m_id)
                return orig_items(db, kind, m_id)

            # Two distinct titles citing the EXACT same grounding_quote_id in one batch:
            # First commits (and appends to hoisted list); second MUST be rejected as overlapping_proposal!
            a1 = QuestionDecision(
                kind="candidate",
                title="同句第一个标题",
                evidence_need="internal",
                source_refs=[SourceRef(segment_id="s4995", revision=1)],
                grounding_quote="合成第4995句发言",
                grounding_quote_id="q1",
            )
            a2 = QuestionDecision(
                kind="candidate",
                title="同句第二个换措辞标题",
                evidence_need="internal",
                source_refs=[SourceRef(segment_id="s4995", revision=1)],
                grounding_quote="合成第4995句发言",
                grounding_quote_id="q1",
            )
            with patch.object(wb, "_items", side_effect=count_action_items):
                wb.commit_detection(agent, rwork, DetectionBatch(actions=[a1, a2]))

            self.assertEqual([], seg_full_scans, "commit_detection MUST NOT full-scan wb_segment")
            self.assertEqual(1, len(action_reads), "wb_detection_action MUST be queried at most ONCE per commit")
            with wb.store.read_transaction() as db:
                t_after = wb.store._get(db, "wb_detection_task", "det-scan-run")
            self.assertTrue(any(i.get("code") == "overlapping_proposal" for i in t_after["issues"]))

    def test_target8_minutes_pipeline_bind_occurrences_and_make_facts_equivalence(self):
        # 1) bind(): non-overlapping str.find parity including overlapping substrings ("aa" in "aaaa").
        cat = catalog([
            {
                "id": "s1",
                "revision": 1,
                "text": "aaaa 测试 aaaa 结束",
                "audio_start_ms": 0,
                "audio_end_ms": 1000,
                "source": "microphone",
                "capture_epoch": "e1",
                "transcript_disputed": False,
            }
        ])
        b1 = bind(Quote(span=1, quote="aa", occurrence=1), cat, {1})
        b2 = bind(Quote(span=1, quote="aa", occurrence=2), cat, {1})
        b3 = bind(Quote(span=1, quote="aa", occurrence=3), cat, {1})
        self.assertEqual((0, 2), (b1["start"], b1["end"]))
        self.assertEqual((2, 4), (b2["start"], b2["end"]))
        self.assertEqual((8, 10), (b3["start"], b3["end"]))
        with self.assertRaisesRegex(ValueError, "引用出现序号超出当前原句范围"):
            bind(Quote(span=1, quote="aa", occurrence=5), cat, {1})
        with self.assertRaisesRegex(ValueError, "引用不在当前核准原句"):
            bind(Quote(span=1, quote="不存在", occurrence=1), cat, {1})

        # 2) occurrences(): edge-case differential parity + 1,000-ref adversarial identical-quote stress.
        edge_refs = [
            {"segment_id": "s1", "source": "microphone", "epoch": "e1", "start_ms": 0, "end_ms": 1000, "quote": "同意", "relation": "direct", "disputed": False},
            # Cross-source overlap in same epoch -> equivalent (NOT added; s2 NOT marked seen!)
            {"segment_id": "s2", "source": "system", "epoch": "e1", "start_ms": 500, "end_ms": 1500, "quote": " 同意 ", "relation": "direct", "disputed": False},
            # Different quote on s2 -> MUST still count!
            {"segment_id": "s2", "source": "system", "epoch": "e1", "start_ms": 2000, "end_ms": 3000, "quote": "补充", "relation": "direct", "disputed": False},
            # Different epoch -> MUST count!
            {"segment_id": "s3", "source": "system", "epoch": "e2", "start_ms": 0, "end_ms": 1000, "quote": "同意", "relation": "direct", "disputed": False},
            # Same source overlap -> MUST count!
            {"segment_id": "s4", "source": "microphone", "epoch": "e1", "start_ms": 100, "end_ms": 900, "quote": "同意", "relation": "direct", "disputed": False},
            # Disputed or reported -> ignored
            {"segment_id": "s5", "source": "microphone", "epoch": "e1", "start_ms": 5000, "end_ms": 6000, "quote": "忽略", "relation": "reported", "disputed": False},
            {"segment_id": "s6", "source": "microphone", "epoch": "e1", "start_ms": 6000, "end_ms": 7000, "quote": "争议", "relation": "direct", "disputed": True},
            # Degenerate interval & None timestamps
            {"segment_id": "s7", "source": "system", "epoch": "e1", "start_ms": 500, "end_ms": 500, "quote": "同意", "relation": "direct", "disputed": False},
            {"segment_id": "s8", "source": "system", "epoch": "e1", "start_ms": None, "end_ms": 1000, "quote": "同意", "relation": "direct", "disputed": False},
            # Out-of-order interval merging check
            {"segment_id": "s9", "source": "microphone", "epoch": "e1", "start_ms": 4000, "end_ms": 5000, "quote": "推进", "relation": "direct", "disputed": False},
            {"segment_id": "s10", "source": "microphone", "epoch": "e1", "start_ms": 1000, "end_ms": 2000, "quote": "推进", "relation": "direct", "disputed": False},
            {"segment_id": "s11", "source": "microphone", "epoch": "e1", "start_ms": 2000, "end_ms": 4000, "quote": "推进", "relation": "direct", "disputed": False},
            {"segment_id": "s12", "source": "system", "epoch": "e1", "start_ms": 2500, "end_ms": 3500, "quote": "推进", "relation": "direct", "disputed": False},
        ]
        self.assertEqual(_ref_occurrences(edge_refs), occurrences(edge_refs))

        # 1,000 non-overlapping refs with identical quote across 2 sources (linear/log performance).
        stress_refs = [
            {
                "segment_id": f"st-{i}",
                "source": "microphone" if i % 2 == 0 else "system",
                "epoch": "e1",
                "start_ms": i * 200,
                "end_ms": i * 200 + 100,
                "quote": "好的",
                "relation": "direct",
                "disputed": False,
            }
            for i in range(1000)
        ]
        t0 = time.perf_counter()
        got_stress = occurrences(stress_refs)
        self.assertLess(time.perf_counter() - t0, 0.05)
        self.assertEqual(1000, got_stress)

        # 3) make_facts(): 600 merged claims + multi-pass variant conflict + empty-then-single non-conflict parity.
        segs = [
            {
                "id": f"s{i}",
                "revision": 1,
                "text": f"第{i}句决定本周五前交付核心方案，也有人提下周一交付。",
                "audio_start_ms": i * 1000,
                "audio_end_ms": i * 1000 + 800,
                "source": "microphone",
                "capture_epoch": "e1",
                "transcript_disputed": False,
            }
            for i in range(1, 601)
        ]
        cat600 = catalog(segs)
        claims, verdicts = [], []
        for i in range(1, 601):
            q = Quote(span=i, quote="本周五前交付核心方案")
            due_val = "本周五" if i % 2 == 1 else "下周一"
            due_q = Quote(span=i, quote="本周五前交付核心方案" if i % 2 == 1 else "下周一交付")
            claims.append(
                Claim(
                    kind="decision",
                    text="交付核心方案",
                    topic="交付计划",
                    refs=[q],
                    fields=[FieldClaim(field="due", value=due_val, refs=[due_q])],
                )
            )
            verdicts.append(
                (
                    Verdict(
                        candidate=i,
                        disposition="retain",
                        supported_fields=["due"],
                        supported_text="交付核心方案",
                        verified_state="stated",
                        evidence=[q],
                    ),
                    {i},
                )
            )
        t0 = time.perf_counter()
        facts = make_facts(claims, verdicts, cat600, "m-mf")
        self.assertLess(time.perf_counter() - t0, 0.2)
        self.assertEqual(1, len(facts))
        self.assertEqual(600, facts[0]["mentions"])
        self.assertEqual(600, len(facts[0]["source_refs"]))
        self.assertEqual({"本周五", "下周一"}, {v["value"] for v in facts[0]["variants"]["due"]})
        self.assertNotIn("due", facts[0]["fields"])

        # Edge parity: first claim has NO 'due', second has '本周五', third has '下周一' -> matches original
        # (original does NOT retain claim 2's single value on rec, so claim 3 does not form a variant).
        c_empty = Claim(kind="decision", text="单独验证", topic="边界", refs=[Quote(span=1, quote="本周五前交付核心方案")])
        c_due1 = Claim(
            kind="decision", text="单独验证", topic="边界",
            refs=[Quote(span=2, quote="本周五前交付核心方案")],
            fields=[FieldClaim(field="due", value="本周五", refs=[Quote(span=2, quote="本周五前交付核心方案")])],
        )
        c_due2 = Claim(
            kind="decision", text="单独验证", topic="边界",
            refs=[Quote(span=3, quote="本周五前交付核心方案")],
            fields=[FieldClaim(field="due", value="下周一", refs=[Quote(span=3, quote="下周一交付")])],
        )
        vs_edge = [
            (Verdict(candidate=1, disposition="retain", supported_fields=[], supported_text="单独验证", verified_state="stated", evidence=[Quote(span=1, quote="本周五前交付核心方案")]), {1}),
            (Verdict(candidate=2, disposition="retain", supported_fields=["due"], supported_text="单独验证", verified_state="stated", evidence=[Quote(span=2, quote="本周五前交付核心方案")]), {2}),
            (Verdict(candidate=3, disposition="retain", supported_fields=["due"], supported_text="单独验证", verified_state="stated", evidence=[Quote(span=3, quote="本周五前交付核心方案")]), {3}),
        ]
        edge_facts = make_facts([c_empty, c_due1, c_due2], vs_edge, cat600, "m-edge")
        self.assertEqual(1, len(edge_facts))
        self.assertNotIn("due", edge_facts[0]["variants"])


if __name__ == "__main__":
    unittest.main()
