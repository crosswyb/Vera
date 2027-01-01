"""V2.1 Part A regressions: single-write End, unified end_grant, status backfill, and fences."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.meeting_archive import _grant_version, _inspect_end_grant, _write_end_grant
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class V21PartARegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.app = create_app(self.root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "claim_audit_enabled": True,
                    "memory_learning_quality_trial": True,
                },
                "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
            })
        self.wb = self.app.extensions["workbench"]
        members = self.wb.store.seed(fixture=True)["members"]
        self.owner = self.wb.store.authenticate(members[0]["token"])
        self.member = self.wb.store.authenticate(members[1]["token"])
        self.agent = self.wb.store.authenticate(members[-1]["token"])
        self.owner_h = {"Authorization": "Bearer " + members[0]["token"]}
        self.member_h = {"Authorization": "Bearer " + members[1]["token"]}
        self.agent_h = {"Authorization": "Bearer " + members[-1]["token"]}
        self.client = self.app.test_client()

        draft = self.app.extensions["workbench_settings"].current.model_dump()
        draft["model"].update(
            enabled=True,
            provider="openai_compatible",
            base_url="http://127.0.0.1:9/v1",
            name="synthetic-chat-v1",
            api_key="fixture-model-key",
        )
        draft["search"].update(enabled=False, use_model_key=False)
        save_resp = self.client.put("/live/v2/settings", headers=self.owner_h, json=draft)
        self.assertEqual(save_resp.status_code, 200, save_resp.get_json())
        self.model_recipient = self.client.get(
            "/live/v2/home", headers=self.owner_h
        ).get_json()["capabilities"]["model_consent"]["recipient_id"]

    def _raw_meeting(self, mid):
        with self.wb.store.read_transaction() as db:
            return self.wb.store._get(db, "wb_meeting", mid)

    def _new_real_meeting(self, *, kind="live", auto_summary=True, model=True):
        created = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成产线评审会",
                data_scope="real",
                input_kind=kind,
                permissions={
                    "model": model,
                    "model_recipient": self.model_recipient if model else None,
                    "search": False,
                    "auto_search": False,
                    "auto_summary": auto_summary,
                },
            ),
            require_recipient=True,
        )
        return created["id"]

    def test_a1_single_write_end_and_sync_lock_fallback(self):
        self.wb.background_archives = True
        mid = self._new_real_meeting(auto_summary=False, model=False)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="合成第一句。"))

        writes = []
        acquire = self.wb.store._acquire_conn

        def traced(*args, **kwargs):
            conn, reusable = acquire(*args, **kwargs)
            if kwargs.get("write"):
                writes.append(1)
            return conn, reusable

        with patch.object(self.wb.store, "_acquire_conn", side_effect=traced):
            resp = self.client.post(f"/live/v2/meetings/{mid}/controls", json={"action": "end"}, headers=self.owner_h)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(len(writes), 1)
        self.assertEqual(resp.get_json()["state"], "ended")
        self.assertTrue(resp.get_json().get("transcript_archive_pending"))

        self.wb.background_archives = False
        mid2 = self._new_real_meeting(auto_summary=False, model=False)
        self.wb.utterance(self.owner, mid2, Utterance(segment_id="s2", text="合成第二句。"))
        with patch.object(self.wb, "archive_meeting", side_effect=sqlite3.OperationalError("database is locked")):
            resp2 = self.client.post(f"/live/v2/meetings/{mid2}/controls", json={"action": "end"}, headers=self.owner_h)
        self.assertEqual(resp2.status_code, 200, resp2.get_json())
        self.assertEqual(resp2.get_json()["state"], "ended")
        self.assertTrue(self._raw_meeting(mid2).get("transcript_archive_pending"))
        self.wb.recover()
        self.assertFalse(self._raw_meeting(mid2).get("transcript_archive_pending"))

    def test_a2_end_grant_persists_across_all_three_paths_and_consumes_once(self):
        for path_name, bg, kind in (
            ("bg_live", True, "live"),
            ("sync_live", False, "live"),
            ("import_audio", True, "audio_file"),
        ):
            with self.subTest(path=path_name):
                self.wb.background_archives = bg
                mid = self._new_real_meeting(kind=kind, auto_summary=True, model=True)
                self.wb.utterance(self.owner, mid, Utterance(segment_id=f"u-{path_name}", text="下周二由周宁完成合成联调并提交报告。"))
                if kind == "audio_file":
                    with self.wb.store.transaction() as db:
                        m = self.wb._meeting(db, self.owner, mid, True)
                        m["audio_import"] = {
                            "import_id": "imp1",
                            "file_name": "合成音频.wav",
                            "state": "completed",
                            "duration_ms": 1000,
                            "processed_ms": 1000,
                        }
                        m["transcript_reading"] = {"state": "pending", "generation": 1, "not_before": 0.0, "needs_original_pass": True}
                        self.wb._save(db, m)
                with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                        patch.object(self.wb, "_maybe_queue_auto_claim_audit", wraps=self.wb._maybe_queue_auto_claim_audit) as q_audit, \
                        patch.object(self.wb, "archive_meeting", side_effect=RuntimeError("crash after end")):
                    if bg and kind == "live":
                        self.wb.control(self.owner, mid, "end")
                    else:
                        with self.assertRaises(RuntimeError):
                            self.wb.control(self.owner, mid, "end")
                    q_sum.assert_not_called()
                    q_audit.assert_not_called()
                    raw = self._raw_meeting(mid)
                    self.assertEqual(raw["state"], "ended")
                    self.assertTrue(raw.get("transcript_archive_pending"))
                    self.assertEqual(_inspect_end_grant(raw)[0], "present")

                with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                        patch.object(self.wb, "_queue_claim_audit", wraps=self.wb._queue_claim_audit) as q_audit:
                    if bg and kind == "live":
                        due = raw["transcript_reading"]["not_before"] + 1
                        with patch("live.transcript_reading_archive.time.time", return_value=due):
                            self.wb.publish_due_transcript_readings()
                            self.wb.publish_due_transcript_readings()
                    else:
                        self.wb.recover()
                        self.wb.recover()
                    self.assertEqual(q_sum.call_count, 1)
                    self.assertEqual(q_audit.call_count, 1)
                    self.assertEqual(_inspect_end_grant(self._raw_meeting(mid))[0], "none")

    def test_a2_original_write_failure_preserves_valid_end_grant_until_retry(self):
        self.wb.background_archives = False
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-fail", text="合成记录：需要核对指标口径。"))
        with patch.object(self.wb.writer, "write", side_effect=OSError("disk full")), \
                patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_maybe_queue_auto_claim_audit", wraps=self.wb._maybe_queue_auto_claim_audit) as q_audit:
            self.wb.control(self.owner, mid, "end")
            q_sum.assert_not_called()
            q_audit.assert_not_called()
        raw = self._raw_meeting(mid)
        self.assertEqual(_inspect_end_grant(raw)[0], "present")
        self.assertTrue(raw.get("transcript_archive_pending"))

        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_maybe_queue_auto_claim_audit", wraps=self.wb._maybe_queue_auto_claim_audit) as q_audit:
            self.wb.retry_original_for_reading(self.owner, mid)
            self.wb.recover()
            self.assertEqual(q_sum.call_count, 1)
            self.assertEqual(q_audit.call_count, 1)

    def test_a2_top_level_end_grant_redacted_and_invalid_or_missing_keys_blocked(self):
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-top", text="合成顶层授权验证句。"))
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, mid, True)
            m.pop("transcript_reading", None)
            m.update(state="ended", ended_at=1000.0, transcript_archive_pending=True, transcript_archive_reading_refresh=False)
            _write_end_grant(m, _grant_version(m))
            self.assertIn("end_grant", m)
            self.wb._save(db, m)

        raw = self._raw_meeting(mid)
        for role in ("owner", "member", "agent"):
            self.assertNotIn("end_grant", self.wb._redact_meeting_for_role(raw, role))
        no_key = {k: v for k, v in raw.items() if k != "end_grant"}
        self.assertEqual(self.wb._home_meeting_sig(raw), self.wb._home_meeting_sig(no_key))

        # Top-level valid end_grant works once without fabricating transcript_reading.
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid)
            self.assertEqual(q_sum.call_count, 1)
        after_top = self._raw_meeting(mid)
        self.assertNotIn("transcript_reading", after_top)
        self.assertIsNone(after_top["end_grant"])

        # Missing key on legacy ended meeting must NEVER auto-queue.
        mid_legacy = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_legacy, Utterance(segment_id="u-leg", text="旧版无键合成会议。"))
        with self.wb.store.transaction() as db:
            ml = self.wb._meeting(db, self.owner, mid_legacy, True)
            ml.update(state="ended", ended_at=1000.0, transcript_archive_pending=True, transcript_archive_reading_refresh=False)
            self.wb._save(db, ml)
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid_legacy)
            q_sum.assert_not_called()

        # Both keys present (corrupted conflict) must stop dispatch and consume both.
        mid_dup = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_dup, Utterance(segment_id="u-dup", text="双键冲突合成会议。"))
        with self.wb.store.transaction() as db:
            md = self.wb._meeting(db, self.owner, mid_dup, True)
            g = _grant_version(md)
            md.update(state="ended", ended_at=1000.0, transcript_archive_pending=True, transcript_archive_reading_refresh=False)
            md["end_grant"] = g
            md["transcript_reading"] = {"state": "pending", "generation": 1, "not_before": 0.0, "end_grant": g}
            self.wb._save(db, md)
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid_dup)
            q_sum.assert_not_called()
        after_dup = self._raw_meeting(mid_dup)
        self.assertNotIn("end_grant", after_dup)
        self.assertIsNone(after_dup["transcript_reading"]["end_grant"])
        with self.wb.store.read_transaction() as db:
            invalid_events_1 = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='summary.end_grant_invalid'",
                (mid_dup,),
            ).fetchone()[0]
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid_dup)
            q_sum.assert_not_called()
        with self.wb.store.read_transaction() as db:
            invalid_events_2 = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='summary.end_grant_invalid'",
                (mid_dup,),
            ).fetchone()[0]
        self.assertEqual(invalid_events_2, invalid_events_1)

    def test_a2_claim_audit_disabled_and_restricted_memory_blocked(self):
        self.wb.capabilities["claim_audit_enabled"] = False
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-noaudit", text="关闭审校但保留纪要的合成会议。"))
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_queue_claim_audit", wraps=self.wb._queue_claim_audit) as q_audit:
            self.wb.control(self.owner, mid, "end")
            self.assertEqual(q_sum.call_count, 1)
            self.assertEqual(q_audit.call_count, 0)
        self.assertIsNone(self._raw_meeting(mid).get("claim_audit"))

        mid_r = self._new_real_meeting(auto_summary=True, model=True)
        with self.wb.store.transaction() as db:
            mr = self.wb._meeting(db, self.owner, mid_r, True)
            mr.update(state="ended", ended_at=1000.0, local_only={"active": False, "restricted_segment_ids": ["s-secret"], "has_resumed_from_local_only": True})
            self.wb._save(db, mr)
            self.assertFalse(self.wb._grant_current(db, mr))
            self.wb.business_memory.schedule(db, mr)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_business_memory_job'").fetchone()[0],
                0,
            )

    def test_a2_revoke_between_end_and_archive_blocks_resurrection(self):
        self.wb.background_archives = True
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-rev", text="结束后撤权再恢复的合成会议。"))
        self.wb.control(self.owner, mid, "end")
        off_resp = self.client.post(
            f"/live/v2/meetings/{mid}/permissions",
            json={"model": False, "search": False, "auto_search": False, "auto_summary": False},
            headers=self.owner_h,
        )
        self.assertEqual(off_resp.status_code, 200, off_resp.get_json())
        on_resp = self.client.post(
            f"/live/v2/meetings/{mid}/permissions",
            json={"model": True, "model_recipient": self.model_recipient, "search": False, "auto_search": False, "auto_summary": True},
            headers=self.owner_h,
        )
        self.assertEqual(on_resp.status_code, 200, on_resp.get_json())
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_maybe_queue_auto_claim_audit", wraps=self.wb._maybe_queue_auto_claim_audit) as q_audit:
            self.wb.archive_meeting(mid, pending="reading")
            q_sum.assert_not_called()
            q_audit.assert_not_called()

    def test_a2_toggle_auto_summary_off_then_on_blocks_resurrection(self):
        self.wb.background_archives = True
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-auto", text="仅切换自动纪要开关的合成会议。"))
        self.wb.control(self.owner, mid, "end")
        off_resp = self.client.post(
            f"/live/v2/meetings/{mid}/permissions",
            json={"model": True, "model_recipient": self.model_recipient, "search": False, "auto_search": False, "auto_summary": False},
            headers=self.owner_h,
        )
        self.assertEqual(off_resp.status_code, 200, off_resp.get_json())
        self.assertEqual(_inspect_end_grant(self._raw_meeting(mid))[0], "none")
        on_resp = self.client.post(
            f"/live/v2/meetings/{mid}/permissions",
            json={"model": True, "model_recipient": self.model_recipient, "search": False, "auto_search": False, "auto_summary": True},
            headers=self.owner_h,
        )
        self.assertEqual(on_resp.status_code, 200, on_resp.get_json())
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_queue_claim_audit", wraps=self.wb._queue_claim_audit) as q_audit:
            self.wb.archive_meeting(mid, pending="reading")
            q_sum.assert_not_called()
            q_audit.assert_not_called()

    def test_a3_status_file_failure_keeps_backfill_without_requeue(self):
        self.wb.background_archives = True
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-st", text="状态文件失败补写测试句。"))
        self.wb.control(self.owner, mid, "end")
        orig_archive = self.wb._archive_file

        def fail_summary(db, m, kind, content, name, *, prepared=None):
            if kind == "summary":
                rec = {"path": m["directory"] + "/03-会议纪要-状态.md", "state": "save_failed", "error": "模拟失败"}
                m.setdefault("base_files", {})["summary"] = rec
                return rec
            return orig_archive(db, m, kind, content, name, prepared=prepared)

        with patch.object(self.wb, "_archive_file", side_effect=fail_summary), \
                patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid, pending="reading")
            self.assertEqual(q_sum.call_count, 1)
        raw = self._raw_meeting(mid)
        self.assertTrue(raw.get("transcript_archive_pending"))
        self.assertIs(raw.get("transcript_archive_reading_refresh"), False)
        self.assertEqual(raw["transcript_reading"]["state"], "pending")
        self.assertEqual(_inspect_end_grant(raw)[0], "none")

        with patch("live.transcript_reading_archive.time.time", return_value=raw["transcript_reading"]["not_before"] + 1), \
                patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum:
            self.wb.archive_meeting(mid, pending="reading")
            self.assertEqual(q_sum.call_count, 0)
        raw_done = self._raw_meeting(mid)
        self.assertFalse(raw_done.get("transcript_archive_pending"))
        self.assertEqual(raw_done["base_files"]["summary"]["state"], "saved")

    def test_a3_cancel_marks_stale_status_and_role_redaction_holds(self):
        mid = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u-cancel", text="撤权后状态文件失效测试。"))
        self.wb.control(self.owner, mid, "end")
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, mid, True)
            m["summary"] = {"state": "pending", "generation": 1, "target": "fp"}
            m["display_shared"] = True
            m["base_files"]["summary"] = {"path": m["directory"] + "/03-会议纪要-状态.md", "state": "saved", "hash": "0" * 64}
            self.wb._stop_pending_summary(db, m, defer_file=True)
            self.assertEqual(m["base_files"]["summary"]["state"], "stale")
            self.assertTrue(m["transcript_archive_pending"])
            self.wb._save(db, m)
        self.wb.recover()
        self.wb.recover()
        file_resp = self.wb.meeting_file(self.owner, mid, "summary")
        self.assertIn("已停止", file_resp["content"])

        member_snap = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.member_h).get_json()["meeting"]
        self.assertNotIn("transcript_reading", member_snap)
        self.assertNotIn("end_grant", member_snap)
        self.assertNotIn("claim_audit", member_snap)
        self.assertEqual(member_snap["title"], "当前会议（共享展示）")

    def test_rollback_prepare_tool_preview_fail_closed_and_apply(self):
        from tools.prepare_v21_rollback import run_prepare

        # 1. Valid pending top-level end_grant drains once and prepares cleanly.
        mid_ok = self._new_real_meeting(kind="audio_file", auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_ok, Utterance(segment_id="u-rb-ok", text="回退前应完成一次派发的合成会议。"))
        with self.wb.store.transaction() as db:
            m_ok = self.wb._meeting(db, self.owner, mid_ok, True)
            m_ok.pop("transcript_reading", None)
            m_ok.update(
                state="ended",
                ended_at=1000.0,
                transcript_archive_pending=True,
                transcript_archive_reading_refresh=False,
            )
            _write_end_grant(m_ok, _grant_version(m_ok))
            self.wb._save(db, m_ok)

        # 2. Restricted / revoked non-reading ended meeting with auto_summary=True must flip auto_summary off.
        mid_rev = self._new_real_meeting(kind="audio_file", auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_rev, Utterance(segment_id="u-rb-rev", text="回退前已撤权不可误发的合成会议。"))
        with self.wb.store.transaction() as db:
            m_rev = self.wb._meeting(db, self.owner, mid_rev, True)
            m_rev.pop("transcript_reading", None)
            m_rev.update(
                state="ended",
                ended_at=1000.0,
                summary={"state": "local_only", "fingerprint": "", "generation": 1},
                transcript_archive_pending=False,
                transcript_archive_reading_refresh=False,
            )
            _write_end_grant(m_rev, None)
            self.wb._save(db, m_rev)

        # Read-only preview mutates nothing and flags both IDs.
        preview = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=False)
        self.assertTrue(preview["ok"])
        self.assertFalse(preview["compatible_for_direct_rollback"])
        self.assertEqual(set(preview["top_level_end_grant_ids"]), {mid_ok, mid_rev})
        self.assertEqual(preview["pending_non_reading_archive_ids"], [mid_ok])
        self.assertEqual(set(preview["risky_auto_summary_ids"]), {mid_ok, mid_rev})
        self.assertIn("end_grant", self._raw_meeting(mid_ok))
        self.assertTrue(self._raw_meeting(mid_rev)["permissions"]["auto_summary"])

        # Fail-closed when write fails during drain: preserves pending bit and end_grant.
        with patch.object(self.wb.writer, "write", side_effect=OSError("disk full")):
            blocked = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=True, wb_override=self.wb)
        self.assertFalse(blocked["ok"])
        self.assertIn("unconsumed_top_level_end_grant_ids", blocked["blockers"])
        self.assertIn("end_grant", self._raw_meeting(mid_ok))
        self.assertTrue(self._raw_meeting(mid_rev)["permissions"]["auto_summary"])

        # Successful apply drains mid_ok once, blocks mid_rev auto_summary resurrection, pops keys, logs events.
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_queue_claim_audit", wraps=self.wb._queue_claim_audit) as q_audit:
            applied = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=True, wb_override=self.wb)
            self.assertEqual(q_sum.call_count, 1)
            self.assertEqual(q_audit.call_count, 1)
        self.assertTrue(applied["ok"])
        self.assertTrue(applied["compatible_for_direct_rollback"])
        self.assertEqual(applied["top_level_end_grant_ids"], [])
        self.assertEqual(set(applied["prepared_meeting_ids"]), {mid_ok, mid_rev})
        self.assertEqual(applied["disabled_auto_summary_ids"], [mid_rev])

        raw_ok = self._raw_meeting(mid_ok)
        raw_rev = self._raw_meeting(mid_rev)
        self.assertNotIn("end_grant", raw_ok)
        self.assertNotIn("end_grant", raw_rev)
        self.assertFalse(raw_rev["permissions"]["auto_summary"])
        with self.wb.store.read_transaction() as db:
            ev_count = db.execute(
                "SELECT COUNT(*) FROM events WHERE json_extract(data, '$.type')='meeting.rollback_prepared' AND meeting IN (?, ?)",
                (mid_ok, mid_rev),
            ).fetchone()[0]
        self.assertEqual(ev_count, 2)

    def test_interrogate_regressions_rollback_edges_and_non_end_revoke_backfill(self):
        import time as _time
        from tools.prepare_v21_rollback import run_prepare

        # Blocker 1: missing auto_summary key with model=True behaves as enabled under Workbench._auto_summary_enabled.
        mid_missing_flag = self._new_real_meeting(kind="audio_file", auto_summary=True, model=True)
        with self.wb.store.transaction() as db:
            m1 = self.wb._meeting(db, self.owner, mid_missing_flag, True)
            m1.pop("transcript_reading", None)
            m1["permissions"].pop("auto_summary", None)
            m1.update(
                state="ended",
                ended_at=1000.0,
                summary={"state": "local_only", "fingerprint": "", "generation": 1},
                transcript_archive_pending=False,
                transcript_archive_reading_refresh=False,
            )
            _write_end_grant(m1, None)
            self.wb._save(db, m1)

        # Blocker 2: top-level end_grant=None coexisting with transcript_reading lacking end_grant.
        mid_coexist = self._new_real_meeting(kind="audio_file", auto_summary=True, model=True)
        with self.wb.store.transaction() as db:
            m2 = self.wb._meeting(db, self.owner, mid_coexist, True)
            m2.update(
                state="ended",
                ended_at=1000.0,
                summary={"state": "local_only", "fingerprint": "", "generation": 1},
                transcript_reading={"state": "ready", "generation": 1, "not_before": 0.0},
                end_grant=None,
                transcript_archive_pending=False,
                transcript_archive_reading_refresh=False,
            )
            self.wb._save(db, m2)

        preview = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=False)
        self.assertEqual(set(preview["risky_auto_summary_ids"]), {mid_missing_flag, mid_coexist})

        applied = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=True, wb_override=self.wb)
        self.assertTrue(applied["ok"])
        self.assertEqual(set(applied["disabled_auto_summary_ids"]), {mid_missing_flag, mid_coexist})
        self.assertEqual(applied["backfilled_reading_none_ids"], [mid_coexist])
        raw1 = self._raw_meeting(mid_missing_flag)
        raw2 = self._raw_meeting(mid_coexist)
        self.assertNotIn("end_grant", raw1)
        self.assertFalse(self.wb._auto_summary_enabled(raw1))
        self.assertNotIn("end_grant", raw2)
        self.assertIn("end_grant", raw2["transcript_reading"])
        self.assertIsNone(raw2["transcript_reading"]["end_grant"])
        self.assertFalse(raw2["permissions"]["auto_summary"])

        # Blocker 3: has_reading=True + transcript_archive_pending=True (ineligible reading) must fail-closed as JSON, not crash.
        mid_pending_reading = self._new_real_meeting(kind="audio_file", auto_summary=True, model=True)
        with self.wb.store.transaction() as db:
            m3 = self.wb._meeting(db, self.owner, mid_pending_reading, True)
            m3.update(
                state="ended",
                ended_at=1000.0,
                transcript_reading={"state": "pending", "generation": 1, "not_before": _time.time() + 9999},
                end_grant=None,
                transcript_archive_pending=True,
                transcript_archive_reading_refresh=True,
            )
            self.wb._save(db, m3)
        blocked = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=True, wb_override=self.wb)
        self.assertFalse(blocked["ok"])
        self.assertIn("pending_archive_ids", blocked["blockers"])
        self.assertIn(mid_pending_reading, blocked["pending_archive_ids"])

        # Blocker 4: non-End revoke with defer_file=False and disk write failure must re-arm reading.state='pending' for online backfill.
        self.wb.background_archives = True
        mid_rev_live = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_rev_live, Utterance(segment_id="u-rev-live", text="非结束撤权在线补写合成句。"))
        self.wb.control(self.owner, mid_rev_live, "end")
        due_init = self._raw_meeting(mid_rev_live)["transcript_reading"]["not_before"] + 1
        with patch("live.transcript_reading_archive.time.time", return_value=due_init):
            self.wb.publish_due_transcript_readings()
        raw_ready = self._raw_meeting(mid_rev_live)
        self.assertEqual(raw_ready["transcript_reading"]["state"], "ready")
        self.assertEqual((raw_ready.get("summary") or {}).get("state"), "pending")

        with patch.object(self.wb.writer, "write", side_effect=OSError("disk full")):
            resp = self.client.post(
                f"/live/v2/meetings/{mid_rev_live}/permissions",
                json={"model": False, "search": False, "auto_search": False, "auto_summary": False},
                headers=self.owner_h,
            )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        raw_after_fail = self._raw_meeting(mid_rev_live)
        self.assertTrue(raw_after_fail.get("transcript_archive_pending"))
        self.assertEqual(raw_after_fail["transcript_reading"]["state"], "pending")
        self.assertEqual(raw_after_fail["base_files"]["summary"]["state"], "save_failed")

        # Once disk recovers and backoff elapses, online publisher drains it without restart.
        with patch("live.transcript_reading_archive.time.time", return_value=raw_after_fail["transcript_reading"]["not_before"] + 1):
            self.wb.publish_due_transcript_readings()
        raw_recovered = self._raw_meeting(mid_rev_live)
        self.assertFalse(raw_recovered.get("transcript_archive_pending"))
        self.assertEqual(raw_recovered["base_files"]["summary"]["state"], "saved")
        self.assertIn("授权已关闭", self.wb.meeting_file(self.owner, mid_rev_live, "summary")["content"])

    def test_carbon_recheck_regressions_recipient_change_and_live_stale_rollback(self):
        from tools.prepare_v21_rollback import run_prepare

        # Finding 4.3: changing model_recipient A -> B -> A while keeping auto_summary=True
        # via the wrapped SpeechWorkbench.permissions route must revoke unconsumed end_grant.
        self.wb.background_archives = True
        mid_rcpt = self._new_real_meeting(auto_summary=True, model=True)
        self.wb.utterance(self.owner, mid_rcpt, Utterance(segment_id="u-rcpt", text="更换接收方撤权合成句。"))
        self.wb.control(self.owner, mid_rcpt, "end")
        self.assertEqual(_inspect_end_grant(self._raw_meeting(mid_rcpt))[0], "present")

        draft_b = self.app.extensions["workbench_settings"].current.model_dump()
        draft_b["model"]["name"] = "synthetic-chat-v2"
        self.assertEqual(self.client.put("/live/v2/settings", headers=self.owner_h, json=draft_b).status_code, 200)
        rcpt_b = self.client.get("/live/v2/home", headers=self.owner_h).get_json()["capabilities"]["model_consent"]["recipient_id"]
        self.assertNotEqual(rcpt_b, self.model_recipient)
        r_switch = self.client.post(
            f"/live/v2/meetings/{mid_rcpt}/permissions",
            json={"model": True, "model_recipient": rcpt_b, "search": False, "auto_search": False, "auto_summary": True},
            headers=self.owner_h,
        )
        self.assertEqual(r_switch.status_code, 200, r_switch.get_json())
        self.assertEqual(_inspect_end_grant(self._raw_meeting(mid_rcpt))[0], "none")
        with patch.object(self.wb, "_queue_summary", wraps=self.wb._queue_summary) as q_sum, \
                patch.object(self.wb, "_queue_claim_audit", wraps=self.wb._queue_claim_audit) as q_audit:
            self.wb.archive_meeting(mid_rcpt, pending="reading")
            q_sum.assert_not_called()
            q_audit.assert_not_called()

        # Finding 2.1: live meeting WITHOUT top-level end_grant but WITH stale summary status file
        # must mark compatible_for_direct_rollback=False until drained.
        mid_stale = self._new_real_meeting(auto_summary=False, model=False)
        self.wb.utterance(self.owner, mid_stale, Utterance(segment_id="u-stale", text="无顶层键但状态文件过期的合成会。"))
        with self.wb.store.transaction() as db:
            ms = self.wb._meeting(db, self.owner, mid_stale, True)
            ms.update(
                state="ended",
                ended_at=1000.0,
                transcript_archive_pending=True,
                transcript_archive_reading_refresh=False,
                transcript_reading={"state": "pending", "generation": 1, "not_before": 0.0},
                base_files={"summary": {"path": ms["directory"] + "/03-会议纪要-状态.md", "state": "stale", "hash": "0" * 64}},
            )
            self.wb._save(db, ms)
        prev_stale = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=False)
        self.assertFalse(prev_stale["compatible_for_direct_rollback"])
        self.assertIn(mid_stale, prev_stale["undrained_summary_status_ids"])
        self.assertIn(mid_stale, prev_stale["pending_archive_ids"])

        # Finding 2.2: non-dict permissions with top-level end_grant=None still initializes auto_summary=False.
        mid_noperm = self._new_real_meeting(kind="audio_file", auto_summary=False, model=False)
        with self.wb.store.transaction() as db:
            mn = self.wb._meeting(db, self.owner, mid_noperm, True)
            mn.pop("transcript_reading", None)
            mn["permissions"] = None
            mn.update(state="ended", ended_at=1000.0, end_grant=None, transcript_archive_pending=False)
            self.wb._save(db, mn)
        app_stale = run_prepare(self.root, db_path=self.root / "state.sqlite3", apply=True, wb_override=self.wb)
        self.assertTrue(app_stale["ok"], app_stale)
        self.assertTrue(app_stale["compatible_for_direct_rollback"])
        self.assertIn(mid_noperm, app_stale["disabled_auto_summary_ids"])
        self.assertEqual(self._raw_meeting(mid_noperm)["permissions"], {"auto_summary": False})
        self.assertEqual(self._raw_meeting(mid_stale)["base_files"]["summary"]["state"], "saved")


if __name__ == "__main__":
    unittest.main()
