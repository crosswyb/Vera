"""50WH Round-5 regression, parity, and 4-harsh-condition tests for:
1. Pure in-memory _ephemeral_interims (0 WAL bytes, 0 write_version bumps, /minutes 304 preserved)
2. Backward-compatible GET /live/v2/meetings/<mid>/snapshot?delta=1&... (compact deltas + fail-safe reset)
3. /live/v2/home decoupling from pure transcript.final + shallow-copy elimination of _clone_json
4. ETag 304 on GET /live/v2/meetings/<mid>/transcript (with Cache-Control: no-store & fail-closed ACL)

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from live import minutes_service
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, NewMeeting, NewQuestion, TranscriptCorrection, Utterance
from tests.workbench_search_fixture import create_app


def _apply_delta_python(prev_snap: dict, raw: dict) -> dict:
    """Reference Python delta applier mirroring frontend mergeSnapshotDelta()."""
    if raw.get("delta") is not True:
        return {k: v for k, v in raw.items() if k not in {"delta", "delta_cursor"}}

    out = dict(prev_snap)
    out["server_time"] = raw.get("server_time", prev_snap.get("server_time"))

    if "segments" in raw:
        out["segments"] = raw["segments"]
    else:
        base = [
            s for s in prev_snap["segments"]
            if not (raw.get("interims_replace") and s.get("type") == "transcript.interim")
        ]
        by_key = {}
        ordered = []
        for src in (base, raw.get("segments_append") or (), raw.get("interims") or ()):
            for seg in src:
                key = seg.get("segment_id") or seg.get("id") or ""
                if key in by_key:
                    ordered[by_key[key]] = seg
                else:
                    by_key[key] = len(ordered)
                    ordered.append(seg)
        ordered.sort(key=lambda s: (s.get("event_seq") or 0, s.get("segment_id") or s.get("id") or ""))
        out["segments"] = ordered[-120:]

    if "meeting" in raw:
        out["meeting"] = raw["meeting"]
    elif "capture_patch" in raw:
        m = dict(prev_snap["meeting"])
        m["capture"] = {**(m.get("capture") or {}), **raw["capture_patch"]}
        out["meeting"] = m

    if "transcript_page" in raw:
        out["transcript_page"] = raw["transcript_page"]
    elif "transcript_page_patch" in raw:
        out["transcript_page"] = {**(prev_snap.get("transcript_page") or {}), **raw["transcript_page_patch"]}

    if "automation_progress" in raw:
        out["automation_progress"] = raw["automation_progress"]
    elif "automation_progress_patch" in raw:
        patch_ap = raw["automation_progress_patch"]
        ap = dict(prev_snap["automation_progress"])
        det_tasks = raw.get("detection_tasks", prev_snap.get("detection_tasks") or [])
        ap["processed"] = patch_ap["processed"]
        ap["pending"] = patch_ap["pending"]
        ap["pending_characters"] = patch_ap["pending_characters"]
        ap["complete"] = bool(patch_ap["all_processed"] and not det_tasks and not ap.get("dismissed"))
        out["automation_progress"] = ap

    if "activity" in raw:
        out["activity"] = raw["activity"]
    elif raw.get("activity_append"):
        out["activity"] = (list(prev_snap.get("activity") or []) + list(raw["activity_append"]))[-40:]

    for key in (
        "segment_count", "questions", "documents", "detection_tasks",
        "speech_gaps", "counts", "capabilities", "output_directory",
        "feishu_pending_status", "feishu_pending_by_question",
    ):
        if key in raw:
            out[key] = raw[key]
    return out


class FiftyWinHuntRound5LivePollingInterimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r5-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state" / "workbench.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "minutes_v2": True,
                    "model_enabled": True,
                    "search_enabled": True,
                    "audio_enabled": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self.store.close)
        seed = self.store.seed(fixture=True)
        self.pid = seed["project_id"]
        self.owner_token = seed["members"][0]["token"]
        self.member_token = seed["members"][1]["token"]
        self.agent_token = seed["members"][3]["token"]
        self.owner = self.store.authenticate(self.owner_token)
        self.member = self.store.authenticate(self.member_token)
        self.agent = self.store.authenticate(self.agent_token)
        self.client = self.app.test_client()
        self.owner_h = {"Authorization": f"Bearer {self.owner_token}"}
        self.member_h = {"Authorization": f"Bearer {self.member_token}"}
        self.agent_h = {"Authorization": f"Bearer {self.agent_token}"}

    def _new_live_meeting(self, title="R5 合成压测会议"):
        m = self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["capture_epochs"] = {
                "ep1": {
                    "state": "recording",
                    "sources": ["microphone", "system"],
                    "gaps": [],
                    "observed_audio": True,
                }
            }
            mm["capture"] = {
                "status": "recording",
                "source": "microphone",
                "updated_at": 1_766_000_000.0,
                "level": 0.2,
            }
            self.wb._save(db, mm)
        return mid

    def _wal_bytes(self):
        wal = Path(str(self.db_path) + "-wal")
        return wal.stat().st_size if wal.exists() else 0

    def _assert_snap_equal(self, actual: dict, expected: dict):
        a = dict(actual)
        e = dict(expected)
        a.pop("server_time", None)
        e.pop("server_time", None)
        self.assertEqual(a, e)

    # ------------------------------------------------------------------
    # 1. Pure in-memory _ephemeral_interims + zero WAL + /minutes 304
    # ------------------------------------------------------------------
    def test_01_ephemeral_interims_zero_wal_preserves_minutes_304_and_lifecycle(self):
        mid = self._new_live_meeting("纯内存临时转写验证")
        self.wb.utterance(self.owner, mid, Utterance(segment_id="base-1", text="第一句正式定稿发言。"))

        # Warm /minutes ETag
        r_min0 = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.owner_h)
        self.assertEqual(r_min0.status_code, 200)
        min_etag = r_min0.headers["ETag"]
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{mid}/minutes?section=focus",
                headers={**self.owner_h, "If-None-Match": min_etag},
            ).status_code,
            304,
        )

        # Checkpoint WAL and capture pre-burst baseline after sync_external_version settles
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        snap_prev_etag = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).headers["ETag"]
        min_etag = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.owner_h).headers["ETag"]
        wal_before = self._wal_bytes()
        wv_before = self.store.write_version
        hv_before = self.wb._home_version
        hpv_before = self.wb._home_page_version

        # 50 streaming transcript.interim updates
        for rev in range(1, 51):
            ev = AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=100 + rev, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:00:00Z", segment_id="live-s1",
                revision=rev, audio_start_ms=1000, audio_end_ms=1000 + rev * 40,
                text=f"实时流式临时转写第 {rev} 版", provider="apple_local",
            )
            ack = self.wb.audio(self.agent, mid, ev)
            self.assertEqual(ack["current_type"], "transcript.interim")
            self.assertEqual(ack["current_revision"], rev)

        # Zero SQLite WAL writes, zero write_version / _home_version bumps!
        self.assertEqual(self._wal_bytes() - wal_before, 0)
        self.assertEqual(self.store.write_version, wv_before)
        self.assertEqual(self.wb._home_version, hv_before)
        self.assertEqual(self.wb._home_page_version, hpv_before)

        # Zero interim rows persisted to SQLite records or events
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.interim'", (mid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='transcript.interim'", (mid,)).fetchone()[0],
                0,
            )

        # /minutes STILL hits 304 Not Modified during active interims!
        r_min_during = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=focus",
            headers={**self.owner_h, "If-None-Match": min_etag},
        )
        self.assertEqual(r_min_during.status_code, 304)

        # /snapshot ETag DID advance and surfaces the live interim cleanly
        r_snap = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot",
            headers={**self.owner_h, "If-None-Match": snap_prev_etag},
        )
        self.assertEqual(r_snap.status_code, 200)
        self.assertNotEqual(r_snap.headers["ETag"], snap_prev_etag)
        self.assertEqual(r_snap.json["segment_count"], 2)
        self.assertEqual(r_snap.json["segments"][-1]["text"], "实时流式临时转写第 50 版")
        self.assertEqual(r_snap.json["segments"][-1]["type"], "transcript.interim")
        self.assertNotIn("interim_payload", r_snap.json["segments"][-1])

        # Idempotent resend succeeds; conflict raises 409; stale revision raises 409
        dup_ev = AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
            seq=150, type="transcript.interim", source="microphone",
            occurred_at="2026-12-26T10:00:00Z", segment_id="live-s1",
            revision=50, audio_start_ms=1000, audio_end_ms=1000 + 50 * 40,
            text="实时流式临时转写第 50 版", provider="apple_local",
        )
        self.assertEqual(self.wb.audio(self.agent, mid, dup_ev)["current_revision"], 50)
        with self.assertRaises(Exception) as conflict_ctx:
            self.wb.audio(self.agent, mid, dup_ev.model_copy(update={"text": "冲突内容"}))
        self.assertEqual(getattr(conflict_ctx.exception, "status", None), 409)
        with self.assertRaises(Exception) as stale_ctx:
            self.wb.audio(self.agent, mid, dup_ev.model_copy(update={"seq": 151, "revision": 49}))
        self.assertEqual(getattr(stale_ctx.exception, "status", None), 409)

        # Promotion to transcript.final clears ephemeral interim and rotates MinutesFence witness
        fence = self.store._minutes_restore_fence
        with self.store.read_transaction(fenced=True) as db:
            tok_before = fence.token(db)
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=160, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:00:05Z", segment_id="live-s1",
                revision=51, audio_start_ms=1000, audio_end_ms=3200,
                text="实时流式最终定稿内容。", provider="apple_local",
            ),
        )
        with self.store.read_transaction(fenced=True) as db:
            self.assertNotEqual(fence.token(db), tok_before)
        self.assertNotIn(mid, self.wb._ephemeral_interims)
        snap_final = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap_final["segment_count"], 2)
        self.assertEqual(snap_final["segments"][-1]["type"], "transcript.final")
        self.assertEqual(snap_final["segments"][-1]["text"], "实时流式最终定稿内容。")

        # Active interim cleared on end_meeting from snapshot, while legacy live-tail promotion still works
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["capture_epochs"] = {}
            self.wb._save(db, mm)
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=170, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:00:10Z", segment_id="live-tail-s2",
                revision=1, audio_start_ms=4000, audio_end_ms=4600,
                text="结束前最后半句", provider="apple_local",
            ),
        )
        self.wb.control(self.owner, mid, "end")
        # Ended meeting snapshot must NOT show lingering interim
        snap_ended = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap_ended["segment_count"], 2)
        self.assertFalse(any(s["type"] == "transcript.interim" for s in snap_ended["segments"]))
        # Tail promotion of live-tail-s2 within LIVE_TRANSCRIPT_TAIL_SECONDS succeeds!
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=171, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:00:11Z", segment_id="live-tail-s2",
                revision=2, audio_start_ms=4000, audio_end_ms=5200,
                text="结束前最后半句补全定稿。", provider="apple_local",
            ),
        )
        self.assertEqual(self.wb.snapshot(self.owner, mid)["segment_count"], 3)

    # ------------------------------------------------------------------
    # 2. Backward-compatible /snapshot?delta=1&... + fail-safe resets
    # ------------------------------------------------------------------
    def test_02_snapshot_delta_parity_section_omission_and_failsafe_resets(self):
        mid = self._new_live_meeting("增量快照协议核验")
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="初始发言内容。"))
        q = self.wb.question(self.owner, mid, NewQuestion(title="测试查证问题"))
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            self.store._put(db, "wb_document", "doc-1", {
                "id": "doc-1", "meeting_id": mid, "question_id": q["id"], "question_version": 1,
                "state": "saved", "basis_stale": False, "path": f"{mm['directory']}/q1.md",
                "hash": "h1", "created_at": 100.0, "content": "文档内容",
            })

        # (a) Without ?delta=1 -> exact unchanged full snapshot (no delta/delta_cursor keys in JSON) + header
        r0 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h)
        self.assertEqual(r0.status_code, 200)
        self.assertNotIn("delta", r0.json)
        self.assertNotIn("delta_cursor", r0.json)
        cursor_hdr = r0.headers.get("X-Vera-Delta-Cursor")
        self.assertTrue(cursor_hdr)
        etag = r0.headers["ETag"]
        held = r0.json

        # (b) Idle delta poll with If-None-Match -> 304 Not Modified (0 bytes)
        r_idle = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_idle.status_code, 304)
        self.assertEqual(len(r_idle.data), 0)

        # (c) Pure interim -> delta: true, omits questions/documents/meeting/activity/counts/feishu
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=20, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:01:00Z", segment_id="live-2",
                revision=1, audio_start_ms=2000, audio_end_ms=2500,
                text="增量临时发言一", provider="apple_local",
            ),
        )
        r_d1 = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_d1.status_code, 200)
        self.assertTrue(r_d1.json["delta"])
        for omitted in ("questions", "documents", "meeting", "activity", "counts", "detection_tasks", "feishu_pending_by_question"):
            self.assertNotIn(omitted, r_d1.json)
        held = _apply_delta_python(held, r_d1.json)
        full_check = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json
        self._assert_snap_equal(held, full_check)
        cursor_hdr = r_d1.headers["X-Vera-Delta-Cursor"]
        etag = r_d1.headers["ETag"]

        # (d) Pure transcript.final promotion -> delta: true, omits questions & documents & feishu
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=21, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:01:02Z", segment_id="live-2",
                revision=2, audio_start_ms=2000, audio_end_ms=3100,
                text="增量正式定稿发言二。", provider="apple_local",
            ),
        )
        r_d2 = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_d2.status_code, 200)
        self.assertTrue(r_d2.json["delta"])
        self.assertEqual(len(r_d2.json["segments_append"]), 1)
        self.assertEqual(r_d2.json["interims"], [])
        for omitted in ("questions", "documents", "detection_tasks", "feishu_pending_by_question"):
            self.assertNotIn(omitted, r_d2.json)
        held = _apply_delta_python(held, r_d2.json)
        full_check2 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json
        self._assert_snap_equal(held, full_check2)
        cursor_hdr = r_d2.headers["X-Vera-Delta-Cursor"]
        etag = r_d2.headers["ETag"]

        # (e) Fail-safe resets (delta: false) across all abnormal conditions:
        # 1) Missing cursor params
        r_missing = self.client.get(f"/live/v2/meetings/{mid}/snapshot?delta=1", headers=self.owner_h)
        self.assertEqual(r_missing.status_code, 200)
        self.assertFalse(r_missing.json["delta"])
        self.assertIn("questions", r_missing.json)

        # 2) Out-of-range since_seq
        r_oor = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr.replace('since_seq=', 'since_seq=999999&ignored=')}",
            headers=self.owner_h,
        )
        self.assertEqual(r_oor.status_code, 200)
        self.assertFalse(r_oor.json["delta"])

        # 3) Server restart (boot_id mismatch)
        r_boot = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr.replace(self.wb.boot_id, 'deadbeef' * 4)}",
            headers=self.owner_h,
        )
        self.assertEqual(r_boot.status_code, 200)
        self.assertFalse(r_boot.json["delta"])

        # 4) Retraction triggers fail-safe full reset
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=22, type="transcript.retracted", source="microphone",
                occurred_at="2026-12-26T10:01:05Z", segment_id="live-2",
                revision=3, audio_start_ms=2000, audio_end_ms=3100,
                text="", provider="apple_local",
            ),
        )
        r_retract = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers=self.owner_h,
        )
        self.assertEqual(r_retract.status_code, 200)
        self.assertFalse(r_retract.json["delta"])
        self.assertIn("ep1:microphone:live-2", r_retract.json["transcript_page"]["retracted_ids"])
        cursor_hdr = r_retract.headers["X-Vera-Delta-Cursor"]

        # 5) External SQLite commit triggers fail-safe full reset
        ext = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            raw = ext.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()[0]
            doc = json.loads(raw)
            doc["title"] = "外部进程改名自愈测试"
            ext.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?", (json.dumps(doc, ensure_ascii=False), mid))
            ext.commit()
        finally:
            ext.close()
        r_ext = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers=self.owner_h,
        )
        self.assertEqual(r_ext.status_code, 200)
        self.assertFalse(r_ext.json["delta"])
        self.assertEqual(r_ext.json["meeting"]["title"], "外部进程改名自愈测试")

        # 6) Role mismatch (owner cursor sent by member) -> fail-safe full reset with member redaction
        owner_cursor = r_ext.headers["X-Vera-Delta-Cursor"]
        r_role = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{owner_cursor}",
            headers=self.member_h,
        )
        self.assertEqual(r_role.status_code, 200)
        self.assertFalse(r_role.json["delta"])
        self.assertNotIn("feishu_pending_by_question", r_role.json)

    # ------------------------------------------------------------------
    # 3. /live/v2/home decoupled from pure transcript.final + 0 _clone_json
    # ------------------------------------------------------------------
    def test_03_home_decoupled_from_pure_final_zero_stale_and_zero_clone_json(self):
        mid = self._new_live_meeting("首页解耦与浅拷贝验证")

        # Initial /home -> coordinator_state == "idle"
        r0 = self.client.get("/live/v2/home", headers=self.owner_h)
        self.assertEqual(r0.status_code, 200)
        etag0 = r0.headers["ETag"]
        m0 = next(x for x in r0.json["meetings"] if x["id"] == mid)
        self.assertEqual(m0["coordinator_state"], "idle")

        # 1st transcript.final flips coordinator_state: idle -> pending -> MUST bust /home ETag!
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=1, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:02:00Z", segment_id="f-1",
                revision=1, audio_start_ms=0, audio_end_ms=1000,
                text="第一句触发问题识别待处理。", provider="apple_local",
            ),
        )
        r1 = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag0})
        self.assertEqual(r1.status_code, 200)
        etag1 = r1.headers["ETag"]
        self.assertNotEqual(etag1, etag0)
        m1 = next(x for x in r1.json["meetings"] if x["id"] == mid)
        self.assertEqual(m1["coordinator_state"], "pending")

        # Warm /minutes & /settings/business-memory ETags before pure finals
        min_etag = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.owner_h).headers["ETag"]
        bm_etag = self.client.get("/live/v2/settings/business-memory", headers=self.owner_h).headers["ETag"]

        # 15 subsequent pure transcript.final events (coordinator_state already pending, no /home field changes)
        # MUST NOT bust /home ETag, while STILL invalidating /minutes & /settings/business-memory!
        for i in range(2, 17):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                    seq=i, type="transcript.final", source="microphone",
                    occurred_at="2026-12-26T10:02:05Z", segment_id=f"f-{i}",
                    revision=1, audio_start_ms=i * 1000, audio_end_ms=i * 1000 + 800,
                    text=f"持续定稿发言第 {i} 句。", provider="apple_local",
                ),
            )
            r_home_304 = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag1})
            self.assertEqual(r_home_304.status_code, 304)

        # /minutes and /settings/business-memory MUST have invalidated on transcript.final!
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{mid}/minutes?section=focus",
                headers={**self.owner_h, "If-None-Match": min_etag},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/live/v2/settings/business-memory",
                headers={**self.owner_h, "If-None-Match": bm_etag},
            ).status_code,
            200,
        )

        # Verify ZERO stale fields: cached /home matches cold DB rebuild verbatim!
        with patch.object(self.wb, "home", side_effect=AssertionError("unchanged home should reuse JSON bytes")):
            cached_home = self.client.get("/live/v2/home", headers=self.owner_h).json
        self.wb.store.bump_write_version(external=True)  # Clear both the object and HTTP bytes caches.
        cold_home = self.client.get("/live/v2/home", headers=self.owner_h).json
        self.assertEqual(cached_home, cold_home)

        # HTTP /live/v2/home route MUST invoke _clone_json ZERO times on both miss and hit!
        with patch.object(Workbench, "_clone_json", side_effect=AssertionError("_clone_json must not run on HTTP /home")):
            self.wb.store.bump_write_version(external=True)
            r_miss = self.client.get("/live/v2/home", headers=self.owner_h)
            r_hit = self.client.get("/live/v2/home", headers=self.owner_h)
            self.assertEqual(r_miss.status_code, 200)
            self.assertEqual(r_hit.status_code, 200)
            self.assertEqual(r_miss.json, r_hit.json)

        # Rename immediately busts /home ETag
        self.wb.rename_meeting(self.owner, mid, "更名后首页失效")
        r_renamed = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag1})
        self.assertEqual(r_renamed.status_code, 200)
        self.assertEqual(next(x["title"] for x in r_renamed.json["meetings"] if x["id"] == mid), "更名后首页失效")

    # ------------------------------------------------------------------
    # 4. ETag 304 on GET /live/v2/meetings/<mid>/transcript
    # ------------------------------------------------------------------
    def test_04_transcript_etag_304_invalidation_and_fail_closed(self):
        mid = self._new_live_meeting("全量转录 ETag 304 验证")
        self.wb.utterance(self.owner, mid, Utterance(segment_id="t1", text="第一句用于转录 ETag。"))

        r1 = self.client.get(f"/live/v2/meetings/{mid}/transcript", headers=self.owner_h)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers.get("Cache-Control"), "no-store")
        etag1 = r1.headers.get("ETag")
        self.assertTrue(etag1)

        # Repeat with If-None-Match -> 304 + Cache-Control: no-store + 0 bytes
        r2 = self.client.get(
            f"/live/v2/meetings/{mid}/transcript",
            headers={**self.owner_h, "If-None-Match": etag1},
        )
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.headers.get("Cache-Control"), "no-store")
        self.assertEqual(len(r2.data), 0)

        # Pure transcript.interim burst does NOT bust /transcript 304!
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=50, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:03:00Z", segment_id="t-live",
                revision=1, audio_start_ms=1000, audio_end_ms=1500,
                text="临时转写不破坏转录 ETag", provider="apple_local",
            ),
        )
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{mid}/transcript",
                headers={**self.owner_h, "If-None-Match": etag1},
            ).status_code,
            304,
        )

        # New transcript.final invalidates /transcript ETag immediately
        self.wb.utterance(self.owner, mid, Utterance(segment_id="t2", text="第二句新增正式转写。"))
        r3 = self.client.get(
            f"/live/v2/meetings/{mid}/transcript",
            headers={**self.owner_h, "If-None-Match": etag1},
        )
        self.assertEqual(r3.status_code, 200)
        self.assertNotEqual(r3.headers["ETag"], etag1)
        self.assertIn("第二句新增正式转写", r3.json["content"])
        etag3 = r3.headers["ETag"]

        # Rename invalidates /transcript ETag immediately
        self.wb.rename_meeting(self.owner, mid, "转录改名测试")
        r4 = self.client.get(
            f"/live/v2/meetings/{mid}/transcript",
            headers={**self.owner_h, "If-None-Match": etag3},
        )
        self.assertEqual(r4.status_code, 200)
        self.assertIn("转录改名测试", r4.json["content"])
        etag4 = r4.headers["ETag"]

        # Manual correction invalidates /transcript ETag immediately
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["capture_epochs"]["ep1"]["state"] = "complete"
            self.wb._save(db, mm)
        self.wb.control(self.owner, mid, "end")
        seg_id = self.wb.snapshot(self.owner, mid)["segments"][0]["segment_id"]
        self.wb.correct_transcript(
            self.owner, mid, seg_id,
            TranscriptCorrection(text="人工校对后的正式句子。", expected_revision=1),
        )
        r5 = self.client.get(
            f"/live/v2/meetings/{mid}/transcript",
            headers={**self.owner_h, "If-None-Match": etag4},
        )
        self.assertEqual(r5.status_code, 200)
        self.assertIn("人工校对后的正式句子", r5.json["content"])
        etag5 = r5.headers["ETag"]

        # Expired meeting MUST fail closed with 409 even when valid If-None-Match is sent!
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["state"] = "expired"
            self.wb._save(db, mm)
        r_exp = self.client.get(
            f"/live/v2/meetings/{mid}/transcript",
            headers={**self.owner_h, "If-None-Match": etag5},
        )
        self.assertEqual(r_exp.status_code, 409)

        # Missing meeting returns 404 even with stale If-None-Match
        self.assertEqual(
            self.client.get(
                "/live/v2/meetings/wb-missing/transcript",
                headers={**self.owner_h, "If-None-Match": etag5},
            ).status_code,
            404,
        )

    # ------------------------------------------------------------------
    # 5. All 4 Harsh Conditions:
    #    (1) Huge account data (500 meetings / 5,000 segs / 400 Qs / 396 docs)
    #    (2) Slow network wire budget (100 KB/s + 300ms RTT)
    #    (3) Constrained/old device (PRAGMA cache_size=-256)
    #    (4) Mid-flight disconnect / reconnect / out-of-order / server restart / concurrency
    # ------------------------------------------------------------------
    def test_05_four_harsh_conditions_scale_slow_net_constrained_and_restart(self):
        mid = self._new_live_meeting("四严酷条件综合压测")
        now = 1_766_000_000.0
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["coordinator_state"] = "pending"
            mm["seq"] = 5000
            mm["semantic_seq"] = 5000
            mm["coordinator_cursor"] = 4990
            self.wb._save(db, mm)

            # (1) Huge scale: 499 background meetings + 5,000 segments + 400 questions + 396 docs
            for i in range(499):
                bg_id = f"wb-h5-{i:04d}"
                self.store._put(db, "wb_meeting", bg_id, {
                    "id": bg_id, "project_id": self.pid, "title": f"历史合成会议 {i}",
                    "state": "ended", "mode": "live", "data_scope": "synthetic", "input_kind": "live",
                    "directory": bg_id, "output_root": str(self.root / "meetings"),
                    "created_at": now - (500 - i) * 300, "ended_at": now - (500 - i) * 300 + 60,
                    "generation": 1, "research_paused": True, "coordinator_state": "idle",
                    "permissions": {"model": True, "search": False, "auto_search": False, "updated_at": 1},
                    "capture": {"status": "stopped", "updated_at": now - (500 - i) * 300 + 60},
                    "recordings": [], "base_files": {}, "summary": {"state": "idle"},
                })
            seg_rows = [
                (
                    "wb_segment",
                    f"{mid}:ep1:microphone:s{i:05d}",
                    json.dumps({
                        "id": f"ep1:microphone:s{i:05d}", "segment_id": f"ep1:microphone:s{i:05d}",
                        "meeting_id": mid, "capture_epoch": "ep1", "stream_id": "microphone",
                        "source": "microphone", "type": "transcript.final", "revision": 1,
                        "event_seq": i, "seq": i, "occurred_at": "2026-12-26T10:00:00Z",
                        "received_at": now - 5000 + i, "first_received_at": now - 5000 + i,
                        "audio_start_ms": i * 600, "audio_end_ms": i * 600 + 550,
                        "text": f"超长合成发言第 {i:05d} 句：核验增量拉取在大规模会议中的端到端等价性。",
                        "provider": "apple_local", "acoustic_revision": 1,
                    }, ensure_ascii=False, separators=(",", ":")),
                )
                for i in range(1, 5001)
            ]
            db.executemany("INSERT INTO records VALUES (?,?,?)", seg_rows)

            q_rows = []
            d_rows = []
            for i in range(400):
                qid = f"hq-{i:04d}"
                q_rows.append(("wb_question", qid, json.dumps({
                    "id": qid, "meeting_id": mid, "title": f"大规模查证问题 {i:04d}",
                    "state": "completed" if i < 396 else "queued",
                    "origin": "coordinator", "version": 1, "generation": 1,
                    "priority": 0, "basis_stale": False, "created_at": now - 4000 + i,
                    "updated_at": now - 3990 + i, "stage": "已完成",
                    "source_refs": [{"segment_id": f"ep1:microphone:s{(i * 10 + 1):05d}", "revision": 1}],
                    "artifact_id": f"hd-{i:04d}" if i < 396 else None,
                    "result": {
                        "evidence_status": "sufficient",
                        "brief": {"short_answer": f"合成核验结论 {i:04d}：" + "详细分析要点。" * 35, "caveat": "无"},
                        "claims": [{"id": f"c{i}", "text": "论点" * 40, "source_id": "s1", "quote": "引文" * 10}],
                        "sources": [{"id": "s1", "title": f"来源{i}", "url": f"https://example.invalid/{i}"}],
                    } if i < 396 else None,
                }, ensure_ascii=False, separators=(",", ":"))))
                if i < 396:
                    d_rows.append(("wb_document", f"hd-{i:04d}", json.dumps({
                        "id": f"hd-{i:04d}", "meeting_id": mid, "question_id": qid, "question_version": 1,
                        "state": "saved", "basis_stale": False, "path": f"{mm['directory']}/hd-{i:04d}.md",
                        "hash": f"h{i:04d}", "created_at": now - 3980 + i, "content": "文档正文" * 50,
                    }, ensure_ascii=False, separators=(",", ":"))))
            db.executemany("INSERT INTO records VALUES (?,?,?)", q_rows)
            db.executemany("INSERT INTO records VALUES (?,?,?)", d_rows)

        # (3) Constrained/old device: clamp SQLite cache to 256 KiB
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")

        r_full = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h)
        self.assertEqual(r_full.status_code, 200)
        full_bytes = len(r_full.data)
        self.assertGreater(full_bytes, 400_000)
        cursor_hdr = r_full.headers["X-Vera-Delta-Cursor"]
        etag = r_full.headers["ETag"]
        held = r_full.json

        # Live interim + delta poll -> >100x wire reduction + exact parity
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=5001, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:15:00Z", segment_id="live-harsh",
                revision=1, audio_start_ms=3_001_000, audio_end_ms=3_001_400,
                text="严酷条件实时临时发言", provider="apple_local",
            ),
        )
        r_di = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_di.status_code, 200)
        self.assertTrue(r_di.json["delta"])
        delta_interim_bytes = len(r_di.data)
        # (2) Slow network (100 KB/s + 300ms RTT): full takes >4.3s raw; delta takes ~0.31s!
        self.assertLess(delta_interim_bytes, full_bytes // 100)
        held = _apply_delta_python(held, r_di.json)
        self._assert_snap_equal(held, self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json)
        cursor_hdr = r_di.headers["X-Vera-Delta-Cursor"]
        etag = r_di.headers["ETag"]

        # Promote to final -> compact delta + exact parity + /home stays 304
        home_etag = self.client.get("/live/v2/home", headers=self.owner_h).headers["ETag"]
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=5002, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:15:02Z", segment_id="live-harsh",
                revision=2, audio_start_ms=3_001_000, audio_end_ms=3_002_200,
                text="严酷条件实时定稿发言。", provider="apple_local",
            ),
        )
        r_df = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_df.status_code, 200)
        self.assertTrue(r_df.json["delta"])
        self.assertLess(len(r_df.data), full_bytes // 50)
        held = _apply_delta_python(held, r_df.json)
        self._assert_snap_equal(held, self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json)
        self.assertEqual(
            self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": home_etag}).status_code,
            304,
        )

        # /transcript repeat hits 304 on 5,000 segments
        r_tr = self.client.get(f"/live/v2/meetings/{mid}/transcript", headers=self.owner_h)
        self.assertEqual(r_tr.status_code, 200)
        self.assertEqual(r_tr.json["segment_count"], 5001)
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{mid}/transcript",
                headers={**self.owner_h, "If-None-Match": r_tr.headers["ETag"]},
            ).status_code,
            304,
        )

        # (4) Concurrency + out-of-order + server restart self-healing
        errors = []

        def _writer():
            try:
                for rev in range(1, 21):
                    self.wb.audio(
                        self.agent,
                        mid,
                        AudioEvent(
                            meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                            seq=6000 + rev, type="transcript.interim", source="microphone",
                            occurred_at="2026-12-26T10:16:00Z", segment_id="conc-seg",
                            revision=rev, audio_start_ms=3_010_000, audio_end_ms=3_010_000 + rev * 30,
                            text=f"并发临时修订 {rev}", provider="apple_local",
                        ),
                    )
                self.wb.audio(
                    self.agent,
                    mid,
                    AudioEvent(
                        meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                        seq=6030, type="transcript.final", source="microphone",
                        occurred_at="2026-12-26T10:16:05Z", segment_id="conc-seg",
                        revision=21, audio_start_ms=3_010_000, audio_end_ms=3_011_500,
                        text="并发定稿完成。", provider="apple_local",
                    ),
                )
            except Exception as exc:
                errors.append(exc)

        def _reader():
            try:
                cli = self.app.test_client()
                c = cursor_hdr
                for _ in range(12):
                    resp = cli.get(
                        f"/live/v2/meetings/{mid}/snapshot?delta=1&{c}",
                        headers={**self.owner_h, "X-Vera-Snapshot-Poll": "1"},
                    )
                    if resp.status_code != 200:
                        raise AssertionError(f"unexpected status {resp.status_code}")
                    c = resp.headers.get("X-Vera-Delta-Cursor", c)
            except Exception as exc:
                errors.append(exc)

        t_w = threading.Thread(target=_writer)
        t_r = threading.Thread(target=_reader)
        t_w.start()
        t_r.start()
        t_w.join(timeout=15)
        t_r.join(timeout=15)
        self.assertEqual(errors, [])

        # Server restart: brand-new app/Workbench instance with old cursor -> clean delta: false reset, zero ghost interims!
        app2 = create_app(
            self.db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True, "search_enabled": True},
            },
        )
        self.addCleanup(app2.extensions["live_store"].close)
        r_restart = app2.test_client().get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers=self.owner_h,
        )
        self.assertEqual(r_restart.status_code, 200)
        self.assertFalse(r_restart.json["delta"])
        self.assertEqual(r_restart.json["segment_count"], 5002)
        self.assertFalse(any(s["type"] == "transcript.interim" for s in r_restart.json["segments"]))

    # ------------------------------------------------------------------
    # 6. Regression: >40 transcript.final burst between delta polls keeps newest 40 activity items
    # ------------------------------------------------------------------
    def test_06_snapshot_delta_activity_burst_60_keeps_newest_40(self):
        mid = self._new_live_meeting("突发活动增量截断回归测试")
        # Initial transcript.final flips coordinator_state idle -> pending so
        # subsequent burst finals stay on the lightweight transcript_final_only delta path.
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=1, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:20:00Z", segment_id="burst-0",
                revision=1, audio_start_ms=0, audio_end_ms=500,
                text="初始定稿触发待识别状态。", provider="apple_local",
            ),
        )

        r0 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h)
        self.assertEqual(r0.status_code, 200)
        held = r0.json
        cursor_hdr = r0.headers["X-Vera-Delta-Cursor"]
        etag = r0.headers["ETag"]

        # Burst of 60 transcript.final events (>40 activity window, <=120 segment window)
        for i in range(1, 61):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                    seq=1 + i, type="transcript.final", source="microphone",
                    occurred_at="2026-12-26T10:20:05Z", segment_id=f"burst-{i}",
                    revision=1, audio_start_ms=i * 1000, audio_end_ms=i * 1000 + 600,
                    text=f"突发定稿发言第 {i} 句。", provider="apple_local",
                ),
            )

        r_delta = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_delta.status_code, 200)
        self.assertTrue(r_delta.json["delta"])
        # Confirm lightweight transcript_final_only incremental path (activity_append, not full activity)
        self.assertNotIn("activity", r_delta.json)
        appended = r_delta.json.get("activity_append") or []
        self.assertEqual(len(appended), 40)
        seqs = [ev["seq"] for ev in appended]
        self.assertEqual(seqs, sorted(seqs))

        held = _apply_delta_python(held, r_delta.json)
        full = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json
        self._assert_snap_equal(held, full)
        self.assertEqual(len(held["activity"]), 40)
        self.assertEqual(held["activity"], full["activity"])
        self.assertEqual(held["activity"][0]["payload"]["segment_id"], "burst-21")
        self.assertEqual(held["activity"][-1]["payload"]["segment_id"], "burst-60")

        # Follow-up transcript.final continues seamlessly without gap
        cursor_hdr = r_delta.headers["X-Vera-Delta-Cursor"]
        etag = r_delta.headers["ETag"]
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="microphone",
                seq=62, type="transcript.final", source="microphone",
                occurred_at="2026-12-26T10:21:05Z", segment_id="burst-61",
                revision=1, audio_start_ms=61_000, audio_end_ms=61_600,
                text="突发之后新增定稿第 61 句。", provider="apple_local",
            ),
        )
        r_next = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot?delta=1&{cursor_hdr}",
            headers={**self.owner_h, "If-None-Match": etag, "X-Vera-Snapshot-Poll": "1"},
        )
        self.assertEqual(r_next.status_code, 200)
        self.assertTrue(r_next.json["delta"])
        self.assertEqual(len(r_next.json.get("activity_append") or []), 1)
        held = _apply_delta_python(held, r_next.json)
        full_next = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h).json
        self._assert_snap_equal(held, full_next)
        self.assertEqual(held["activity"][-1]["payload"]["segment_id"], "burst-61")

    # ------------------------------------------------------------------
    # 7. Regression: delete_meeting() clears ephemeral interims strictly after commit
    # ------------------------------------------------------------------
    def test_07_delete_meeting_concurrent_interim_zero_ephemeral_leak(self):
        # (a) Deterministic pre-commit race window on delete_failed path (Tx1 commits, Tx2 rmtree fails)
        mid1 = self._new_live_meeting("删除失败竞态防泄漏")
        with self.store.read_transaction() as db:
            mm1 = self.store._get(db, "wb_meeting", mid1)
            (Path(mm1["output_root"]) / mm1["directory"]).mkdir(parents=True, exist_ok=True)
        self.wb.audio(
            self.agent,
            mid1,
            AudioEvent(
                meeting_id=mid1, capture_epoch="ep1", stream_id="microphone",
                seq=1, type="transcript.interim", source="microphone",
                occurred_at="2026-12-26T10:25:00Z", segment_id="pre-del-1",
                revision=1, audio_start_ms=0, audio_end_ms=400,
                text="删除前已有临时转写", provider="apple_local",
            ),
        )
        self.assertIn(mid1, self.wb._ephemeral_interims)

        in_delete_tx1 = threading.Event()
        interim_sneak_done = threading.Event()
        sneak1 = {}

        def _sneak_interim(target_mid, seq_num, seg_id, start_ev, done_ev, box):
            try:
                if not start_ev.wait(timeout=5):
                    box["error"] = TimeoutError("timed out waiting for delete tx1")
                    return
                self.wb.audio(
                    self.agent,
                    target_mid,
                    AudioEvent(
                        meeting_id=target_mid, capture_epoch="ep1", stream_id="microphone",
                        seq=seq_num, type="transcript.interim", source="microphone",
                        occurred_at="2026-12-26T10:25:01Z", segment_id=seg_id,
                        revision=1, audio_start_ms=500, audio_end_ms=900,
                        text="提交前窗口挤入的临时转写", provider="apple_local",
                    ),
                )
                with self.wb._ephemeral_lock:
                    box["present_before_commit"] = target_mid in self.wb._ephemeral_interims
            except Exception as exc:
                box["error"] = exc
            finally:
                done_ev.set()

        orig_save = self.wb._save
        tx1_hooked = [False]

        def _save_hook_fail(db, m, *args, **kwargs):
            orig_save(db, m, *args, **kwargs)
            if m.get("id") == mid1 and m.get("state") == "deleting" and not tx1_hooked[0]:
                tx1_hooked[0] = True
                in_delete_tx1.set()
                self.assertTrue(interim_sneak_done.wait(timeout=5))

        t1 = threading.Thread(
            target=_sneak_interim,
            args=(mid1, 900, "race-seg-fail", in_delete_tx1, interim_sneak_done, sneak1),
        )
        t1.start()
        with patch.object(self.wb, "_save", side_effect=_save_hook_fail), \
             patch("live.workbench.shutil.rmtree", side_effect=PermissionError("模拟目录占用")):
            with self.assertRaises(Exception) as del_err:
                self.wb.delete_meeting(self.owner, mid1, mid1)
            self.assertEqual(getattr(del_err.exception, "status", None), 409)
        t1.join(timeout=5)
        self.assertIsNone(sneak1.get("error"))
        self.assertTrue(sneak1.get("present_before_commit"))
        with self.wb._ephemeral_lock:
            self.assertNotIn(mid1, self.wb._ephemeral_interims)
            self.assertNotIn(mid1, self.wb._ephemeral_levels)
            self.assertNotIn(mid1, self.wb._interim_seq)
            self.assertNotIn(mid1, self.wb._ephemeral_seq)
            self.assertNotIn(mid1, self.wb._ended_interim_tails)

        # (b) Deterministic pre-commit race window on full delete path; verify cleared right after Tx1 commit AND after Tx2 commit
        mid2 = self._new_live_meeting("正常删除竞态防泄漏")
        in_delete_tx1_b = threading.Event()
        interim_sneak_done_b = threading.Event()
        sneak2 = {}
        tx2_entry_seen = []

        orig_mfd = self.wb._meeting_for_deletion
        tx1_hooked_b = [False]

        def _save_hook_ok(db, m, *args, **kwargs):
            orig_save(db, m, *args, **kwargs)
            if m.get("id") == mid2 and m.get("state") == "deleting" and not tx1_hooked_b[0]:
                tx1_hooked_b[0] = True
                in_delete_tx1_b.set()
                self.assertTrue(interim_sneak_done_b.wait(timeout=5))

        def _mfd_hook(db, principal, target_mid):
            res = orig_mfd(db, principal, target_mid)
            if target_mid == mid2 and res.get("state") == "deleting":
                with self.wb._ephemeral_lock:
                    read_only = bool(db.execute("PRAGMA query_only").fetchone()[0])
                    tx2_entry_seen.append((read_only, mid2 in self.wb._ephemeral_interims))
            return res

        t2 = threading.Thread(
            target=_sneak_interim,
            args=(mid2, 901, "race-seg-ok", in_delete_tx1_b, interim_sneak_done_b, sneak2),
        )
        t2.start()
        with patch.object(self.wb, "_save", side_effect=_save_hook_ok), \
             patch.object(self.wb, "_meeting_for_deletion", side_effect=_mfd_hook):
            del_res = self.wb.delete_meeting(self.owner, mid2, mid2)
        t2.join(timeout=5)
        self.assertTrue(del_res["deleted"])
        self.assertIsNone(sneak2.get("error"))
        self.assertTrue(sneak2.get("present_before_commit"))
        # Neither the read-only path check nor the final write may see a late interim.
        self.assertEqual(tx2_entry_seen, [(True, False), (False, False)])
        with self.wb._ephemeral_lock:
            self.assertNotIn(mid2, self.wb._ephemeral_interims)
            self.assertNotIn(mid2, self.wb._ephemeral_levels)
            self.assertNotIn(mid2, self.wb._interim_seq)
            self.assertNotIn(mid2, self.wb._ephemeral_seq)

        # Late interim after delete_meeting must be rejected and leave zero RAM entry
        with self.assertRaises(Exception) as late_err:
            self.wb.audio(
                self.agent,
                mid2,
                AudioEvent(
                    meeting_id=mid2, capture_epoch="ep1", stream_id="microphone",
                    seq=902, type="transcript.interim", source="microphone",
                    occurred_at="2026-12-26T10:25:05Z", segment_id="late-after-del",
                    revision=1, audio_start_ms=1000, audio_end_ms=1200,
                    text="删除后迟到临时转写", provider="apple_local",
                ),
            )
        self.assertIn(getattr(late_err.exception, "status", None), (404, 409))
        with self.wb._ephemeral_lock:
            self.assertNotIn(mid2, self.wb._ephemeral_interims)

        # (c) Concurrent multi-threaded interim flood racing delete_meeting()
        mid3 = self._new_live_meeting("并发高频临时转写删除压测")
        flood_started = threading.Event()
        unexpected_errors = []

        def _interim_flood():
            for rev in range(1, 50):
                try:
                    self.wb.audio(
                        self.agent,
                        mid3,
                        AudioEvent(
                            meeting_id=mid3, capture_epoch="ep1", stream_id="microphone",
                            seq=1000 + rev, type="transcript.interim", source="microphone",
                            occurred_at="2026-12-26T10:26:00Z", segment_id="flood-seg",
                            revision=rev, audio_start_ms=1000, audio_end_ms=1000 + rev * 20,
                            text=f"并发删除洪泛修订 {rev}", provider="apple_local",
                        ),
                    )
                    flood_started.set()
                except Exception as exc:
                    if getattr(exc, "status", None) in (404, 409):
                        flood_started.set()
                        break
                    unexpected_errors.append(exc)
                    flood_started.set()
                    break

        t3 = threading.Thread(target=_interim_flood)
        t3.start()
        self.assertTrue(flood_started.wait(timeout=5))
        del_res3 = self.wb.delete_meeting(self.owner, mid3, mid3)
        t3.join(timeout=10)
        self.assertTrue(del_res3["deleted"])
        self.assertEqual(unexpected_errors, [])
        with self.wb._ephemeral_lock:
            self.assertNotIn(mid3, self.wb._ephemeral_interims)
            self.assertNotIn(mid3, self.wb._interim_seq)
            self.assertNotIn(mid3, self.wb._ephemeral_seq)


    def _live_event(self, mid, seq, *, source="microphone", stage="final"):
        return self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id=source, seq=seq,
            type=f"transcript.{stage}", source=source, occurred_at="2026-12-26T10:00:00Z",
            segment_id=f"s{seq}", revision=1, audio_start_ms=seq * 100,
            audio_end_ms=seq * 100 + 50, text=f"合成发言 {seq}", provider="apple_local",
        ))

    def _poll(self, mid, *, cursor="", etag="", headers=None):
        path = f"/live/v2/meetings/{mid}/snapshot"
        if cursor:
            path += "?delta=1&" + cursor
        h = {**(headers or self.owner_h), "X-Vera-Snapshot-Poll": "1"}
        if etag:
            h["If-None-Match"] = etag
        return self.client.get(path, headers=h)

    def test_cursor_never_outlives_a_read_that_lost_its_validator(self):
        for initial in (True, False):
            with self.subTest(initial=initial):
                mid = self._new_live_meeting()
                cursor = "" if initial else self._poll(mid).headers["X-Vera-Delta-Cursor"]
                hook = "_snapshot_in" if initial else "_snapshot_delta_in"
                original = getattr(self.wb, hook)

                def write_during_read():
                    self.wb.rename_meeting(self.owner, mid, "新会议名")
                    self.wb.question(self.owner, mid, NewQuestion(title="已提交的问题"))

                # The reader has pinned its WAL snapshot before this call.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    def interleave(*args, **kwargs):
                        pool.submit(write_during_read).result(timeout=5)
                        return original(*args, **kwargs)

                    with patch.object(self.wb, hook, side_effect=interleave):
                        stale = self._poll(mid, cursor=cursor)
                self.assertEqual(stale.status_code, 200)
                self.assertNotIn("ETag", stale.headers)
                self.assertNotIn("X-Vera-Delta-Cursor", stale.headers)
                self.assertNotIn("delta_cursor", stale.json)
                fresh = self._poll(mid)
                self.assertEqual(fresh.json["meeting"]["title"], "新会议名")
                self.assertEqual([q["title"] for q in fresh.json["questions"]], ["已提交的问题"])
                self.assertEqual(self._poll(
                    mid, cursor=fresh.headers["X-Vera-Delta-Cursor"], etag=fresh.headers["ETag"],
                ).status_code, 304)

    def test_cursor_rejects_other_meeting_wrong_validator_and_mixed_fields(self):
        first, second = self._new_live_meeting("甲"), self._new_live_meeting("乙")
        first_cursor = self._poll(first).headers["X-Vera-Delta-Cursor"]
        base = self._poll(second)
        old_cursor = base.headers["X-Vera-Delta-Cursor"]
        for variant in ('W/' + base.headers["ETag"], base.headers["ETag"][:-1] + '-gzip"'):
            with self.subTest(variant=variant[:2]):
                idle = self._poll(second, cursor=old_cursor, etag=variant)
                self.assertEqual(idle.status_code, 304)
                self.assertEqual(idle.headers["ETag"], variant)
        for etag in ("", base.headers["ETag"]):
            with self.subTest(cross_meeting=bool(etag)):
                response = self._poll(second, cursor=first_cursor, etag=etag)
                self.assertEqual(response.status_code, 200)
                self.assertIs(response.json["delta"], False)
                self.assertEqual(response.json["meeting"]["id"], second)
        self._live_event(second, 1)
        current = self._poll(second)
        new_cursor = current.headers["X-Vera-Delta-Cursor"]
        both = base.headers["ETag"] + ", " + current.headers["ETag"]
        with self.subTest(validator_list=True):
            mixed = self._poll(second, cursor=old_cursor, etag=both)
            self.assertEqual(mixed.status_code, 200)
            self.assertIs(mixed.json["delta"], False)
        for cursor in (old_cursor, new_cursor.replace("since_seq=", "since_seq=999999&old=")):
            with self.subTest(mixed_fields=cursor != old_cursor):
                response = self._poll(second, cursor=cursor, etag=current.headers["ETag"])
                self.assertEqual(response.status_code, 200)
                self.assertIs(response.json["delta"], False)
                self._assert_snap_equal(_apply_delta_python({}, response.json), current.json)
        self.wb.capabilities["model_enabled"] = False
        updated = self._poll(second, cursor=new_cursor, etag=current.headers["ETag"])
        self.assertEqual(updated.status_code, 200)
        self._assert_snap_equal(_apply_delta_python(current.json, updated.json), self._poll(second).json)

    def test_cursor_keeps_latest_activity_across_large_live_bursts(self):
        mid = self._new_live_meeting()
        base = self._poll(mid)
        for seq in range(1, 42):
            self._live_event(mid, seq)
        update = self._poll(mid, cursor=base.headers["X-Vera-Delta-Cursor"], etag=base.headers["ETag"])
        self.assertTrue(update.json["delta"])
        merged = _apply_delta_python(base.json, update.json)
        self.assertEqual([e["seq"] for e in merged["activity"]],
                         [e["seq"] for e in self._poll(mid).json["activity"]])

    def test_cursor_pages_interleaved_interims_without_skipping_a_tied_final(self):
        mid = self._new_live_meeting()
        self._live_event(mid, 1, source="system", stage="interim")
        for seq in range(1, 120):
            self._live_event(mid, seq)
        base = self._poll(mid)
        for seq in (120, 121, 122):
            self._live_event(mid, seq)
            delta = self._poll(mid, cursor=base.headers["X-Vera-Delta-Cursor"], etag=base.headers["ETag"])
            full = self._poll(mid)
            with self.subTest(count=seq):
                merged = _apply_delta_python(base.json, delta.json)
                boundary = full.json["transcript_page"]["next_before"]
                older = self.wb.earlier_segments(self.owner, mid, boundary)["segments"]
                visible = [s["id"] for s in older + full.json["segments"] if s["type"] == "transcript.final"]
                self.assertEqual(len(set(visible)), seq)
                self.assertEqual(len(visible), seq)
                self._assert_snap_equal(merged, full.json)
            base = full


if __name__ == "__main__":
    unittest.main()
