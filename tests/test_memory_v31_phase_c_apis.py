"""V3.1 Phase C APIs, F7/M30/M31 consent, realtime screening/reminders, corrections, 5s undo, cleanups, and job recovery tests."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from live.business_memory import LearningPaused
from live.workbench_api import LocalOnlyStopReceipt
from live.workbench_contracts import (
    AudioImport,
    AudioImportFinish,
    MeetingPermissions,
    NewMeeting,
    Utterance,
)
from live_api import create_app


class MemoryV31PhaseCApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-v31-phase-c-api-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state" / "workbench.sqlite3"
        self.settings_path = self.root / "state" / "providers.json"
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(
            json.dumps({
                "model": {
                    "enabled": True,
                    "provider": "deepseek",
                    "name": "deepseek-chat",
                    "base_url": "http://127.0.0.1:9/v1",
                    "api_key": "sk-synthetic-v31-test-secret",
                },
                "search": {"enabled": False, "provider": "tavily", "base_url": "", "api_key": ""},
            }),
            encoding="utf-8",
        )
        self.env_patch = mock.patch.dict(
            os.environ,
            {"ZSJH_ALLOW_LOOPBACK_PROVIDER": "true"},
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.settings_path,
                "WORKBENCH_SPEECH_TOKEN": "synthetic-speech-tok-v31",
                "WORKBENCH_CAPABILITIES": {
                    "minutes_v2": True,
                    "model_enabled": True,
                    "search_enabled": False,
                    "audio_enabled": True,
                    "memory_learning_quality_trial": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.ask = self.app.extensions["meeting_ask"]
        self.addCleanup(self.store.close)
        self.addCleanup(self.ask.close)

        seed = self.store.seed(fixture=True)
        self.project_id = seed["project_id"]
        self.owner = seed["members"][0]
        self.member = seed["members"][1]
        self.agent = seed["members"][3]
        self.owner_h = {
            "Authorization": f"Bearer {self.owner['token']}",
            "Origin": "http://localhost",
        }
        self.member_h = {
            "Authorization": f"Bearer {self.member['token']}",
            "Origin": "http://localhost",
        }
        self.native_h = {
            "Authorization": f"Bearer {self.agent['token']}",
            "Origin": "http://localhost",
            "X-ZSJH-Speech-Token": "synthetic-speech-tok-v31",
        }
        self.client = self.app.test_client()
        self.recipient = self.ask.current_recipient()
        self.rid = self.recipient["recipient_id"]

    def _create_ended_meeting(self, title: str, segments: list[tuple[str, str]], *, occurred_at: str = "2026-11-25T14:30:00+08:00"):
        perms = MeetingPermissions(model=True, model_recipient=self.rid)
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title=title,
                input_kind="live",
                permissions=perms,
                occurred_at=occurred_at,
                time_source="session_clock",
                time_trusted=True,
            ),
            require_recipient=True,
        )
        mid = m["id"]
        for sid, text in segments:
            self.wb.utterance(self.owner, mid, Utterance(segment_id=sid, text=text), interactive=True)
        self.wb.control(self.owner, mid, "end")
        return mid

    def _enable_cross_meeting_assist(self, **extra):
        payload = {
            "recipient_id": self.rid,
            "enabled": True,
            "realtime": True,
            "history": True,
            "artifact_contract": 1,
            "learn_future": True,
            "allow_history_questions": True,
            "cross_meeting_assist": True,
            **extra,
        }
        resp = self.client.put("/live/v2/settings/business-memory", headers=self.owner_h, json=payload)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.json

    # ------------------------------------------------------------------
    # 1. F7 Unified Consent, M30 Legacy Scope Isolation & M31 Contraction
    # ------------------------------------------------------------------
    def test_f7_unified_consent_m30_legacy_isolation_and_m31_contraction(self):
        # Legacy user enables legacy v10 memory without cross_meeting_assist (M30)
        r_legacy = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "artifact_contract": 1,
                "keep_legacy_scope": True,
            },
        )
        self.assertEqual(r_legacy.status_code, 200)
        self.assertFalse(r_legacy.json["cross_meeting_assist"])
        self.assertEqual(r_legacy.json["consent_mode"], "legacy")
        self.assertTrue(r_legacy.json["optin_dismissed_keep_old"])
        # Sanitized recipient identity never leaks raw API key
        self.assertIn("recipient_identity", r_legacy.json)
        self.assertNotIn("sk-synthetic", json.dumps(r_legacy.json, ensure_ascii=False))

        # Add a legacy v10 manual card -> remains 100% readable in legacy mode
        r_add = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers=self.owner_h,
            json={
                "kind": "rule",
                "subject": "星桥服务器",
                "key": "部署台数",
                "scope": "生产环境",
                "text": "星桥生产环境部署三台服务器，保留扩容位。",
                "aliases": ["星桥"],
            },
        )
        self.assertEqual(r_add.status_code, 201)
        self.assertEqual(len(r_add.json["entries"]), 1)

        # In legacy M30 mode, ending a meeting schedules ZERO wb_memory_fact_job and live screening returns None
        m_hist = self._create_ended_meeting("星桥历史会", [("s1", "星桥生产环境最终定为三台服务器。")])
        with self.store.read_transaction() as db:
            self.assertIsNone(
                self.wb.business_memory._read(db, "wb_memory_fact_job", f"{self.project_id}:{m_hist}")
            )
        m_live = self.wb.create(
            self.owner,
            NewMeeting(title="星桥交付推进会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_live, Utterance(segment_id="l1", text="星桥生产环境还是按两台排期吧。"))
        self.assertIsNone(
            self.wb.business_memory.screen_in_meeting_candidates(
                self.owner, m_live, [{"segment_id": "l1", "revision": 1, "text": "星桥生产环境还是按两台排期吧。"}], self.rid,
            )
        )
        r_cont_legacy = self.client.get(f"/live/v2/meetings/{m_live}/continuity", headers=self.owner_h)
        self.assertEqual(r_cont_legacy.status_code, 200)
        self.assertIsNone(r_cont_legacy.json["pre_meeting_summary"])
        self.assertEqual(r_cont_legacy.json["active_reminders"], [])

        # F7 single opt-in enables cross_meeting_assist
        enabled_body = self._enable_cross_meeting_assist()
        self.assertTrue(enabled_body["cross_meeting_assist"])
        self.assertEqual(enabled_body["consent_mode"], "enabled")
        self.assertTrue(enabled_body["capabilities"]["in_meeting_local"])
        self.assertTrue(enabled_body["capabilities"]["in_meeting_model"])

        # M31 fine-grained sub-capability contraction: disable in_meeting_model while keeping in_meeting_local
        r_cap = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "cross_meeting_assist": True,
                "capabilities": {
                    "in_meeting_local": True,
                    "in_meeting_model": False,
                    "history_catalog": False,
                },
            },
        )
        self.assertEqual(r_cap.status_code, 200)
        self.assertTrue(r_cap.json["capabilities"]["in_meeting_local"])
        self.assertFalse(r_cap.json["capabilities"]["in_meeting_model"])
        self.assertFalse(r_cap.json["capabilities"]["history_catalog"])

        screened = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_live, [{"segment_id": "l1", "revision": 1, "text": "星桥服务器生产环境还是按两台排期吧。"}], self.rid,
        )
        self.assertIsNotNone(screened)
        self.assertTrue(screened["authorized_local"])
        self.assertFalse(screened["authorized_model"])

        # Revoking cross_meeting_assist transitions to revoked mode and creates a verified revocation cleanup
        r_rev = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "cross_meeting_assist": False,
            },
        )
        self.assertEqual(r_rev.status_code, 200)
        self.assertEqual(r_rev.json["consent_mode"], "revoked")
        r_cln = self.client.get("/live/v2/business-memory/cleanups", headers=self.owner_h)
        self.assertEqual(r_cln.status_code, 200)
        self.assertGreaterEqual(len(r_cln.json["cleanups"]), 1)
        self.assertEqual(r_cln.json["cleanups"][0]["status"], "cleaned")

    # ------------------------------------------------------------------
    # 2. Locked Cross-Worker Job & Realtime Methods + Chapter Map-Reduce
    # ------------------------------------------------------------------
    def test_locked_fact_job_contract_catalog_cap_live_yield_and_chapters(self):
        self._enable_cross_meeting_assist()
        m1 = self._create_ended_meeting(
            "星桥生产配置定案会",
            [("s1", "因为压测未过，星桥生产环境最终定为 3 台服务器，必须保留扩容位。")],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m1,
            [{
                "id": "fact-star-3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "3 台服务器",
                "numeric_value": 3,
                "unit": "count",
                "qualifiers": [{"role": "requirement", "text": "必须保留扩容位", "evidence_ids": [1]}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        # Create a second ended meeting for 星桥 -> scheduled automatically on end
        m2 = self._create_ended_meeting(
            "星桥排期复核会",
            [("s1", "星桥生产环境正式改回 2 台服务器，原三台方案替换，继续保留扩容位。")],
            occurred_at="2026-12-30T10:00:00+08:00",
        )
        work = self.wb.business_memory.claim_fact_job(self.agent, self.recipient)
        self.assertIsNotNone(work)
        for required_key in (
            "meeting_id", "meeting_date", "project_id", "lease", "phase",
            "segments", "before", "after", "catalog", "catalog_ref_map",
            "auth_epoch", "recipient_id",
        ):
            self.assertIn(required_key, work)
        # m1's auto-scheduled job may claim first; finish m1 cleanly if claimed first
        if work["meeting_id"] == m1:
            self.wb.business_memory.check_fact_work(self.agent, work, self.rid, dispatch=True)
            self.wb.business_memory.finish_fact_job(
                self.agent, m1, work["lease"], self.rid, parsed_facts=[], catalog_ref_map=work["catalog_ref_map"],
            )
            work = self.wb.business_memory.claim_fact_job(self.agent, self.recipient)
            self.assertIsNotNone(work)

        self.assertEqual(work["meeting_id"], m2)
        self.assertEqual(work["phase"], "direct_extract")
        self.assertIsInstance(work["catalog"], list)
        self.assertGreaterEqual(len(work["catalog"]), 1)
        catalog_bytes = len(json.dumps(work["catalog"], ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(catalog_bytes, 2048)
        # Never expose internal fact IDs inside wire catalog
        self.assertNotIn("fact-star-3", json.dumps(work["catalog"], ensure_ascii=False))
        self.assertIn("c1", work["catalog_ref_map"])

        # Starting a live meeting before dispatch pauses work cleanly via LearningPaused
        live_blocker = self.wb.create(
            self.owner,
            NewMeeting(title="临时紧急会议", permissions=MeetingPermissions()),
        )["id"]
        with self.assertRaises(LearningPaused):
            self.wb.business_memory.check_fact_work(self.agent, work, self.rid, dispatch=False)
        self.wb.control(self.owner, live_blocker, "end")

        # Re-claim and finish using c1 local catalog ref
        work2 = self.wb.business_memory.claim_fact_job(self.agent, self.rid)
        self.assertEqual(work2["meeting_id"], m2)
        self.assertTrue(self.wb.business_memory.check_fact_work(self.agent, work2, self.rid, dispatch=True, request_timeout=15))
        done = self.wb.business_memory.finish_fact_job(
            self.agent,
            m2,
            work2["lease"],
            self.rid,
            parsed_facts=[{
                "id": "fact-star-2-new",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "2 台服务器",
                "numeric_value": 2,
                "unit": "count",
                "changes": [{"relation": "replace", "target": "c1", "aspect_key": "server_count"}],
                "evidence_ids": [1],
            }],
            catalog_ref_map=work2["catalog_ref_map"],
        )
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["published"], 1)
        settled = self.wb.business_memory.resolve_issue_state(self.owner, "星桥", "server_count", "生产环境")
        self.assertEqual(settled["status"], "active")
        self.assertEqual(settled["active"]["id"], "fact-star-2-new")

        # Mixed-initiative meeting (>1 initiative mentioned) must produce empty catalog []
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m1,
            [{
                "id": "fact-qs-1",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "青杉",
                "subject": "青杉样机",
                "aspect_key": "acceptance_rule",
                "scope": "出厂前",
                "value": "连续 48 小时温升复测",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        m_mixed = self._create_ended_meeting(
            "双项目周例会",
            [("s1", "今天同时对一下星桥服务器和青杉样机的交付计划。")],
        )
        # Drain any queued job before m_mixed
        while True:
            w = self.wb.business_memory.claim_fact_job(self.agent, self.rid)
            self.assertIsNotNone(w)
            if w["meeting_id"] == m_mixed:
                self.assertEqual(w["catalog"], [])
                self.assertEqual(w["catalog_ref_map"], {})
                self.wb.business_memory.check_fact_work(self.agent, w, self.rid, dispatch=True)
                self.wb.business_memory.finish_fact_job(self.agent, m_mixed, w["lease"], self.rid, parsed_facts=[])
                break
            self.wb.business_memory.check_fact_work(self.agent, w, self.rid, dispatch=True)
            self.wb.business_memory.finish_fact_job(self.agent, w["meeting_id"], w["lease"], self.rid, parsed_facts=[])

        # Long >12,000 char meeting partitions into chapter_extract phases and commits on final chapter
        long_segs = [(f"seg-{i}", f"第 {i} 段详细技术讨论记录：" + ("架构容量核对与冗余验证细节。" * 36)) for i in range(1, 32)]
        m_long = self._create_ended_meeting("超长技术评审会", long_segs)
        w_ch1 = self.wb.business_memory.claim_fact_job(self.agent, self.rid)
        self.assertEqual(w_ch1["meeting_id"], m_long)
        self.assertEqual(w_ch1["phase"], "chapter_extract")
        self.assertGreater(w_ch1["chapter_total"], 1)
        self.assertEqual(w_ch1["catalog"], [])
        for ch_i in range(w_ch1["chapter_total"]):
            cur_w = w_ch1 if ch_i == 0 else self.wb.business_memory.claim_fact_job(self.agent, self.rid)
            self.assertEqual(cur_w["chapter_index"], ch_i)
            self.wb.business_memory.check_fact_work(self.agent, cur_w, self.rid, dispatch=True)
            res = self.wb.business_memory.finish_fact_job(
                self.agent, m_long, cur_w["lease"], self.rid, parsed_facts=[],
            )
            if ch_i + 1 < w_ch1["chapter_total"]:
                self.assertEqual(res["status"], "chapter_saved")
            else:
                self.assertEqual(res["status"], "done")

    # ------------------------------------------------------------------
    # 3. Realtime Screening Latency, Reminder Fence, Shared Display,
    #    Corrections, 5s Undo Rejections, Source Invalidation & Cleanups
    # ------------------------------------------------------------------
    def test_realtime_reminders_corrections_5s_undo_source_invalidation_and_cleanups(self):
        self._enable_cross_meeting_assist()
        m_base = self._create_ended_meeting(
            "星桥初版排期会",
            [("s1", "星桥生产环境首期先按 2 台服务器估算。")],
            occurred_at="2026-11-01T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_base,
            [{
                "id": "fact-star-init-2",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "2 台服务器",
                "numeric_value": 2,
                "unit": "count",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        m_decisive = self._create_ended_meeting(
            "星桥生产配置定案会",
            [("s1", "因为压测未过，星桥生产环境最终改为 3 台服务器，保留扩容位。")],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_decisive,
            [{
                "id": "fact-star-decisive-3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "3 台服务器",
                "numeric_value": 3,
                "unit": "count",
                "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                "changes": [{"relation": "replace", "target": "fact-star-init-2", "aspect_key": "server_count"}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        # Generic title "周会" stays silent until transcript mentions 星桥
        m_generic = self.wb.create(
            self.owner,
            NewMeeting(title="周会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        c_silent = self.client.get(f"/live/v2/meetings/{m_generic}/continuity", headers=self.owner_h).json
        self.assertIsNone(c_silent["pre_meeting_summary"])

        # Mentioning homophone "新桥" must NOT match 星桥 for proactive reminder (M04)
        self.wb.utterance(self.owner, m_generic, Utterance(segment_id="g-homophone", text="新桥生产环境服务器按两台排期。"))
        scr_homo = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_generic,
            [{"segment_id": "g-homophone", "revision": 1, "text": "新桥生产环境服务器按两台排期。"}],
            self.rid,
        )
        self.assertEqual(scr_homo["candidates"], [])

        # Mentioning exact "星桥" unlocks <= 3-line pre-meeting summary and screens numeric_diff in < 15 ms p95
        self.wb.utterance(self.owner, m_generic, Utterance(segment_id="g-star", text="星桥生产环境服务器还是按两台排期吧。"))
        c_active = self.client.get(f"/live/v2/meetings/{m_generic}/continuity", headers=self.owner_h).json
        self.assertIsNotNone(c_active["pre_meeting_summary"])
        self.assertLessEqual(len(c_active["pre_meeting_summary"]["lines"]), 3)

        timings_ms = []
        for _ in range(25):
            t0 = time.perf_counter()
            scr = self.wb.business_memory.screen_in_meeting_candidates(
                self.owner,
                m_generic,
                [{"segment_id": "g-star", "revision": 1, "text": "星桥生产环境服务器还是按两台排期吧。"}],
                self.rid,
            )
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
        timings_ms.sort()
        p95_ms = timings_ms[int(len(timings_ms) * 0.95)]
        self.assertLessEqual(p95_ms, 15.0, f"p95 too slow: {p95_ms:.2f}ms")
        self.assertEqual(len(scr["candidates"]), 1)
        cand = scr["candidates"][0]
        self.assertEqual(cand["alert_kind"], "numeric_diff")

        # Stale revision (2s self-correction M13) is rejected before publishing!
        stale_pub = self.wb.business_memory.publish_in_meeting_reminder(
            self.owner,
            m_generic,
            {
                "issue_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "active_id": cand["active_id"],
                "active_version": cand["active_version"],
                "alert_kind": "numeric_diff",
                "trigger_segment_id": "g-star",
                "trigger_revision": 99,
            },
        )
        self.assertFalse(stale_pub["published"])
        self.assertEqual(stale_pub["reason"], "trigger_segment_revised")

        # Valid reminder publishes cleanly, deduplicates repeats, and redacts under display_shared=1
        ok_pub = self.wb.business_memory.publish_in_meeting_reminder(
            self.owner,
            m_generic,
            {
                "issue_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "active_id": cand["active_id"],
                "active_version": cand["active_version"],
                "alert_kind": "numeric_diff",
                "trigger_segment_id": "g-star",
                "trigger_revision": 1,
                "title": "数量和上次定案不同",
                "body": "11 月 25 日定为 3 台，保留扩容位。这次要调整吗？",
            },
        )
        self.assertTrue(ok_pub["published"])
        dup_pub = self.wb.business_memory.publish_in_meeting_reminder(
            self.owner,
            m_generic,
            {
                "issue_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "active_id": cand["active_id"],
                "active_version": cand["active_version"],
                "alert_kind": "numeric_diff",
            },
        )
        self.assertFalse(dup_pub["published"])
        self.assertEqual(dup_pub["reason"], "duplicate")

        # Non-owner forbidden from continuity; shared display hides all private fields on both /continuity and /snapshot
        self.assertEqual(
            self.client.get(f"/live/v2/meetings/{m_generic}/continuity", headers=self.member_h).status_code,
            403,
        )
        shared_cont = self.client.get(
            f"/live/v2/meetings/{m_generic}/continuity?display_shared=1", headers=self.owner_h,
        ).json
        self.assertTrue(shared_cont["display_shared"])
        self.assertIsNone(shared_cont["pre_meeting_summary"])
        self.assertEqual(shared_cont["active_reminders"], [])
        self.assertNotIn("星桥", json.dumps(shared_cont, ensure_ascii=False))

        shared_snap = self.client.get(
            f"/live/v2/meetings/{m_generic}/snapshot?display_shared=1", headers=self.owner_h,
        ).json
        self.assertEqual(shared_snap["meeting"]["title"], "当前会议（共享展示）")
        self.assertEqual(shared_snap["continuity"]["active_reminders"], [])

        # wrong_link + 5s undo success, then wrong_link + concurrent edit rejection (409), and real 新桥 client not banned (M15)
        r_wrong = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={
                "action": "wrong_link",
                "issue_id": cand["issue_id"],
                "target_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "meeting_id": m_generic,
                "segment_id": "g-star",
            },
        )
        self.assertEqual(r_wrong.status_code, 200)
        undo_tok = r_wrong.json["undo_token"]
        self.assertTrue(undo_tok)

        # Undo within 5s restores association
        r_undo_ok = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "undo_correction", "undo_token": undo_tok},
        )
        self.assertEqual(r_undo_ok.status_code, 200)
        self.assertTrue(r_undo_ok.json["applied"])

        # Second wrong_link followed by concurrent owner edit -> undo must fail 409 ("记录已变化，暂时无法恢复")
        r_wrong2 = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={
                "action": "wrong_link",
                "issue_id": cand["issue_id"],
                "target_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "meeting_id": m_generic,
                "segment_id": "g-star",
            },
        )
        undo_tok2 = r_wrong2.json["undo_token"]
        r_edit = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={
                "action": "edit",
                "issue_id": cand["issue_id"],
                "owner_note": "客户要求下周二前核实机柜供电",
            },
        )
        self.assertEqual(r_edit.status_code, 200)
        r_undo_conflict = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "undo_correction", "undo_token": undo_tok2},
        )
        self.assertEqual(r_undo_conflict.status_code, 409)
        self.assertIn("暂时无法恢复", r_undo_conflict.json["error"])

        # Real homophone client "新桥" in its own meeting is NOT banned by wrong_link on 星桥 (M15)
        m_xinqiao = self._create_ended_meeting(
            "新桥客户启动会",
            [("s1", "新桥测试环境先部署 1 台服务器联调。")],
        )
        ing_xq = self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_xinqiao,
            [{
                "id": "fact-xinqiao-1",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "新桥",
                "subject": "新桥服务器",
                "aspect_key": "server_count",
                "scope": "测试环境",
                "value": "1 台服务器",
                "numeric_value": 1,
                "unit": "count",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        self.assertEqual(ing_xq["diagnostics"]["accepted"], 1)

        # Settings issues search: searching older "2 台" auto-expands history on 星桥!
        r_search = self.client.get(
            "/live/v2/settings/business-memory/issues?q=首期先按 2 台",
            headers=self.owner_h,
        )
        self.assertEqual(r_search.status_code, 200)
        star_grp = next(g for g in r_search.json["groups"] if g["initiative"] == "星桥")
        self.assertTrue(star_grp["issues"][0]["auto_expand_history"])
        self.assertIn("fact-star-init-2", star_grp["issues"][0]["matched_version_ids"])

        # R4-M2 & M21: Excluding/deleting decisive 3-server meeting shows "依据失效 · 当前无法确认" and NEVER resurrects 2-server!
        self.wb.business_memory.exclude(self.owner, m_decisive, True)
        r_issues_inv = self.client.get("/live/v2/settings/business-memory/issues", headers=self.owner_h).json
        star_issue_inv = next(
            i for g in r_issues_inv["groups"] if g["initiative"] == "星桥" for i in g["issues"]
        )
        self.assertEqual(star_issue_inv["status"], "source_invalidated")
        self.assertEqual(star_issue_inv["status_label"], "依据失效 · 当前无法确认")
        self.assertTrue(star_issue_inv["source_invalidated"])
        settled_after_del = self.wb.business_memory.resolve_issue_state(self.owner, "星桥", "server_count", "生产环境")
        self.assertIsNone(settled_after_del["active"])

        # M34 / M51 Forget async cleanup: defer verification -> stays "cleaning" ("已停止使用，正在清理") until verified!
        self.wb.capabilities["defer_forget_cleanup_verification"] = True
        try:
            r_forget = self.client.post(
                "/live/v2/business-memory/corrections",
                headers=self.owner_h,
                json={"action": "forget", "issue_id": star_issue_inv["issue_id"]},
            )
            self.assertEqual(r_forget.status_code, 200)
            self.assertIsNone(r_forget.json["undo_token"])
            self.assertEqual(r_forget.json["cleanup"]["status"], "cleaning")
            self.assertEqual(r_forget.json["cleanup"]["status_label"], "已停止使用，正在清理")

            r_cln_mid = self.client.get("/live/v2/business-memory/cleanups", headers=self.owner_h).json
            self.assertTrue(r_cln_mid["has_cleaning"])

            # Verify cleanup transitions cleaning -> cleaned once residuals are confirmed zero
            r_cln_done = self.client.post("/live/v2/business-memory/cleanups/verify", headers=self.owner_h, json={}).json
            self.assertFalse(r_cln_done["has_cleaning"])
            verified_row = next(c for c in r_cln_done["cleanups"] if c["id"] == r_forget.json["cleanup"]["id"])
            self.assertEqual(verified_row["status"], "cleaned")
            self.assertIsNotNone(verified_row["verified_at"])
        finally:
            self.wb.capabilities.pop("defer_forget_cleanup_verification", None)

    # ------------------------------------------------------------------
    # 4. M44/M55 Original Date Confirmation, M50 Job Recovery & /local-only/resume
    # ------------------------------------------------------------------
    def test_original_date_confirmation_job_recovery_and_local_only_resume_route(self):
        self._enable_cross_meeting_assist()
        # Imported recording without trusted date -> history_only until POST /original-date confirms date (M44/M55)
        perms = MeetingPermissions(model=True, model_recipient=self.rid)
        m_imp = self.wb.create(
            self.owner,
            NewMeeting(title="青杉导入历史录音", input_kind="audio_file", permissions=perms),
            require_recipient=True,
        )["id"]
        created_before = self.wb.snapshot(self.owner, m_imp)["meeting"]["created_at"]
        self.wb.begin_import(
            self.agent,
            m_imp,
            AudioImport(import_id="imp-qs-1", file_name="qs.wav", duration_ms=15000, bytes=64000, provider="apple_local"),
        )
        self.wb.utterance(self.owner, m_imp, Utterance(segment_id="i1", text="青杉出厂前统一做连续 48 小时温升复测。"))
        self.wb.finish_import(self.agent, m_imp, AudioImportFinish(import_id="imp-qs-1", state="completed"))
        self.wb.control(self.owner, m_imp, "end")

        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_imp,
            [{
                "id": "fact-qs-imp",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "青杉",
                "subject": "青杉样机",
                "aspect_key": "temp_test",
                "scope": "出厂前",
                "value": "连续 48 小时温升复测",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        st_untrusted = self.wb.business_memory.resolve_issue_state(self.owner, "青杉", "temp_test", "出厂前")
        self.assertEqual(st_untrusted["status"], "history_only")
        self.assertIsNone(st_untrusted["active"])

        r_date = self.client.post(
            f"/live/v2/meetings/{m_imp}/original-date",
            headers=self.owner_h,
            json={"occurred_at": "2026-11-18", "time_source": "user_confirmed"},
        )
        self.assertEqual(r_date.status_code, 200)
        self.assertEqual(r_date.json["meeting"]["occurred_at"], "2026-11-18")
        self.assertTrue(r_date.json["meeting"]["time_trusted"])
        self.assertEqual(r_date.json["meeting"]["created_at"], created_before)
        st_trusted = self.wb.business_memory.resolve_issue_state(self.owner, "青杉", "temp_test", "出厂前")
        self.assertEqual(st_trusted["status"], "active")
        self.assertEqual(st_trusted["active"]["id"], "fact-qs-imp@r2")

        # M50 Job recovery: outcome_unknown refuses resume_unsent (409) and requires explicit confirm_resend or mark_completed
        w = self.wb.business_memory.claim_fact_job(self.agent, self.rid)
        self.assertIsNotNone(w)
        self.wb.business_memory.check_fact_work(self.agent, w, self.rid, dispatch=True)
        self.wb.business_memory.finish_fact_job(self.agent, w["meeting_id"], w["lease"], self.rid, error="outcome_unknown")

        r_check = self.client.post(
            f"/live/v2/settings/business-memory/jobs/{w['meeting_id']}/recover",
            headers=self.owner_h,
            json={"action": "check_outcome", "recipient_id": self.rid},
        )
        self.assertEqual(r_check.status_code, 200)
        self.assertEqual(r_check.json["dispatch_state"], "outcome_unknown")

        r_illegal_resume = self.client.post(
            f"/live/v2/settings/business-memory/jobs/{w['meeting_id']}/recover",
            headers=self.owner_h,
            json={"action": "resume_unsent", "recipient_id": self.rid},
        )
        self.assertEqual(r_illegal_resume.status_code, 409)

        r_resend = self.client.post(
            f"/live/v2/settings/business-memory/jobs/{w['meeting_id']}/recover",
            headers=self.owner_h,
            json={"action": "confirm_resend", "recipient_id": self.rid, "confirm_resend": True},
        )
        self.assertEqual(r_resend.status_code, 200)
        self.assertEqual(r_resend.json["status"], "queued")

        # POST /live/v2/meetings/<mid>/local-only/resume end-to-end with SpeechWorkbench.resume_local_only
        m_live = self.wb.create(
            self.owner,
            NewMeeting(title="星桥实时切换测试", permissions=perms),
            require_recipient=True,
        )["id"]
        r_sw = self.client.post(
            f"/live/v2/meetings/{m_live}/local-only",
            headers=self.owner_h,
            json={"capture_epoch": "ep-1", "reason": "user_clicked"},
        )
        self.assertEqual(r_sw.status_code, 200)
        r_rcpt = self.client.post(
            f"/live/v2/meetings/{m_live}/local-only/receipt",
            headers=self.native_h,
            json=LocalOnlyStopReceipt(
                meeting_id=m_live,
                capture_epoch="ep-1",
                cloud_stopped=True,
                buffer_cleared=True,
                fallback_provider="qwen_local",
            ).model_dump(),
        )
        self.assertEqual(r_rcpt.status_code, 200)
        self.assertEqual(r_rcpt.json["state"], "local_only")

        r_res = self.client.post(
            f"/live/v2/meetings/{m_live}/local-only/resume",
            headers=self.owner_h,
            json={
                "resume_text_model": True,
                "resume_cloud_audio": False,
                "model_recipient": self.rid,
            },
        )
        self.assertEqual(r_res.status_code, 200, r_res.get_data(as_text=True))
        self.assertFalse(r_res.json["active"])
        self.assertEqual(r_res.json["resume_gen"], 1)
        self.assertTrue(r_res.json["text_model_resumed"])
        self.assertFalse(r_res.json["cloud_audio_resumed"])

    # ------------------------------------------------------------------
    # 5. Orthogonal Matrix: Pin Authority, Revoke History, Ignore Scope,
    #    Undo Failure Reasons (Expired / Source Deleted / Consent Revoked),
    #    and M18/M19 Recipient Change Recovery Categorization
    # ------------------------------------------------------------------
    def test_orthogonal_correction_undo_and_recipient_change_matrix(self):
        self._enable_cross_meeting_assist()
        m1 = self._create_ended_meeting(
            "星桥一轮评审",
            [("s1", "星桥生产环境定为 3 台服务器。")],
            occurred_at="2026-11-25T14:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m1,
            [{
                "id": "fact-mat-star",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "3 台服务器",
                "numeric_value": 3,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        m2 = self._create_ended_meeting(
            "青杉一轮评审",
            [("s1", "青杉出厂前做 48 小时温升复测。")],
            occurred_at="2026-11-26T14:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m2,
            [{
                "id": "fact-mat-qs",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "青杉",
                "subject": "青杉样机",
                "aspect_key": "acceptance_rule",
                "scope": "出厂前",
                "value": "48 小时温升复测",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        issues_before = self.client.get("/live/v2/settings/business-memory/issues", headers=self.owner_h).json
        star_iid = next(i["issue_id"] for g in issues_before["groups"] if g["initiative"] == "星桥" for i in g["issues"])
        qs_iid = next(i["issue_id"] for g in issues_before["groups"] if g["initiative"] == "青杉" for i in g["issues"])

        # Pinning 青杉 moves 青杉 group first in display order without altering 星桥 or 青杉 settlement authority
        r_pin = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "pin", "issue_id": qs_iid, "pinned": True},
        )
        self.assertEqual(r_pin.status_code, 200)
        issues_pinned = self.client.get("/live/v2/settings/business-memory/issues", headers=self.owner_h).json
        self.assertEqual(issues_pinned["groups"][0]["initiative"], "青杉")

        # Ignore suppresses current meeting reminder ONLY; a new meeting still receives candidate alerts
        live_a = self.wb.create(
            self.owner,
            NewMeeting(title="星桥跟进会A", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, live_a, Utterance(segment_id="u1", text="星桥生产环境改为 2 台服务器。"))
        scr_a = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, live_a, [{"segment_id": "u1", "revision": 1, "text": "星桥生产环境改为 2 台服务器。"}], self.rid,
        )
        c_a = scr_a["candidates"][0]
        self.wb.business_memory.publish_in_meeting_reminder(
            self.owner,
            live_a,
            {
                "issue_id": c_a["issue_id"],
                "aspect_key": c_a["aspect_key"],
                "scope": c_a["scope"],
                "active_id": c_a["active_id"],
                "active_version": c_a["active_version"],
                "alert_kind": c_a["alert_kind"],
            },
        )
        self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "ignore", "meeting_id": live_a, "issue_id": star_iid, "aspect_key": c_a["aspect_key"]},
        )
        self.assertEqual(
            self.client.get(f"/live/v2/meetings/{live_a}/continuity", headers=self.owner_h).json["active_reminders"],
            [],
        )
        live_b = self.wb.create(
            self.owner,
            NewMeeting(title="星桥跟进会B", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        scr_b = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, live_b, [{"segment_id": "u2", "revision": 1, "text": "星桥生产环境改为 2 台服务器。"}], self.rid,
        )
        self.assertFalse(scr_b["candidates"][0]["already_suppressed"])

        # Matrix over 3 undo_correction rejection causes: expired_5s, consent_revoked, source_excluded
        for failure_mode in ("expired_5s", "consent_revoked", "source_excluded"):
            with self.subTest(undo_failure_mode=failure_mode):
                self._enable_cross_meeting_assist()
                m_src = self._create_ended_meeting(
                    f"蓝鲸矩阵会-{failure_mode}",
                    [("s1", "蓝鲸生产环境定为 5 台服务器。")],
                )
                self.wb.business_memory.ingest_v11_facts(
                    self.owner,
                    m_src,
                    [{
                        "id": f"fact-bw-{failure_mode}",
                        "modality": "confirmed",
                        "kind": "decision",
                        "initiative": "蓝鲸",
                        "subject": "蓝鲸服务器",
                        "aspect_key": "server_count",
                        "scope": "生产环境",
                        "value": "5 台服务器",
                        "numeric_value": 5,
                        "unit": "台",
                        "evidence_ids": [1],
                    }],
                    recipient_id=self.rid,
                )
                bw_live = self.wb.create(
                    self.owner,
                    NewMeeting(title=f"蓝鲸实时-{failure_mode}", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
                    require_recipient=True,
                )["id"]
                self.wb.utterance(self.owner, bw_live, Utterance(segment_id="b1", text="蓝鲸生产环境按 2 台服务器。"))
                r_wl = self.client.post(
                    "/live/v2/business-memory/corrections",
                    headers=self.owner_h,
                    json={
                        "action": "wrong_link",
                        "target_id": f"fact-bw-{failure_mode}",
                        "meeting_id": bw_live,
                        "segment_id": "b1",
                    },
                )
                tok = r_wl.json["undo_token"]
                if failure_mode == "expired_5s":
                    with self.store.transaction() as db:
                        ukey = f"{self.project_id}:undo:{tok}"
                        udoc = self.wb.business_memory._read(db, "wb_memory_control", ukey)
                        udoc["expires_at"] = time.time() - 1.0
                        self.store._put(db, "wb_memory_control", ukey, udoc)
                elif failure_mode == "consent_revoked":
                    self.client.put(
                        "/live/v2/settings/business-memory",
                        headers=self.owner_h,
                        json={"recipient_id": self.rid, "enabled": True, "realtime": True, "history": True, "cross_meeting_assist": False},
                    )
                elif failure_mode == "source_excluded":
                    self.wb.business_memory.exclude(self.owner, bw_live, True)

                r_undo = self.client.post(
                    "/live/v2/business-memory/corrections",
                    headers=self.owner_h,
                    json={"action": "undo_correction", "undo_token": tok},
                )
                self.assertEqual(r_undo.status_code, 409)

        # Revoke ("标为作废") stops current execution & active reminders while keeping timeline history queryable!
        self._enable_cross_meeting_assist()
        r_revoke = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "revoke", "issue_id": star_iid},
        )
        self.assertEqual(r_revoke.status_code, 200)
        st_revoked = self.wb.business_memory.resolve_issue_state(self.owner, "星桥", "server_count", "生产环境")
        self.assertEqual(st_revoked["status"], "revoked")
        self.assertIsNone(st_revoked["active"])
        issues_rev = self.client.get("/live/v2/settings/business-memory/issues?q=3 台服务器", headers=self.owner_h).json
        star_after_rev = next(i for g in issues_rev["groups"] if g["initiative"] == "星桥" for i in g["issues"])
        self.assertEqual(star_after_rev["status"], "revoked")
        self.assertEqual(star_after_rev["status_label"], "已作废")
        self.assertGreaterEqual(len(star_after_rev["timeline"]), 1)

        # M18/M19: Stale fact job from previous recipient surfaces as "recipient_changed" in recovery_items
        with self.store.transaction() as db:
            self.store._put(db, "wb_memory_fact_job", f"{self.project_id}:{m1}", {
                "id": f"{self.project_id}:{m1}",
                "project_id": self.project_id,
                "meeting_id": m1,
                "recipient_id": "f" * 64,
                "status": "paused",
                "dispatch_state": "unsent",
                "updated_at": time.time(),
            })
        rec_items = self.client.get("/live/v2/settings/business-memory/issues", headers=self.owner_h).json["recovery_items"]
        m1_rec = next(r for r in rec_items if r["meeting_id"] == m1)
        self.assertEqual(m1_rec["category"], "recipient_changed")

    def test_pure_v10_antecedent_screening_and_reminder_publish_roundtrip(self):
        self._enable_cross_meeting_assist()
        # Add ONLY a pure legacy v10 card (zero wb_memory_fact rows in DB!)
        r_v10 = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers=self.owner_h,
            json={
                "kind": "rule",
                "subject": "海川网关",
                "key": "部署台数",
                "scope": "生产环境",
                "text": "海川网关生产环境固定部署 4 台。",
                "aliases": ["海川"],
            },
        )
        self.assertEqual(r_v10.status_code, 201)
        m_live = self.wb.create(
            self.owner,
            NewMeeting(title="海川上线会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_live, Utterance(segment_id="hc-1", text="海川网关生产环境改为部署 2 台。"))
        scr = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_live,
            [{"segment_id": "hc-1", "revision": 1, "text": "海川网关生产环境改为部署 2 台。"}],
            self.rid,
        )
        self.assertIsNotNone(scr)
        self.assertEqual(len(scr["candidates"]), 1)
        cand = scr["candidates"][0]
        pub = self.wb.business_memory.publish_in_meeting_reminder(
            self.owner,
            m_live,
            {
                "issue_id": cand["issue_id"],
                "aspect_key": cand["aspect_key"],
                "scope": cand["scope"],
                "active_id": cand["active_id"],
                "active_version": cand["active_version"],
                "alert_kind": cand["alert_kind"],
                "trigger_segment_id": "hc-1",
                "trigger_revision": 1,
            },
        )
        self.assertTrue(pub["published"], pub)
        self.assertEqual(pub["reminder"]["active_generation"], "v10")
        cont = self.client.get(f"/live/v2/meetings/{m_live}/continuity", headers=self.owner_h).json
        self.assertEqual(len(cont["active_reminders"]), 1)
        ret = self.wb.business_memory.retract_in_meeting_reminder(
            self.owner, m_live, pub["reminder"]["id"], reason="user_dismissed",
        )
        self.assertTrue(ret["retracted"])

    def test_wave35_lifecycle_deref_supplement_backfill_exemption_disputed_guard_and_zero_dirty_cache(self):
        """Cover Wave 3.5 root-cause fixes: M24 cache zero-dirty-read, M07 supplement transitive retirement,
        M02/M44/M55 out-of-order backfill, M25/M26 modifier chain deref + revoked reminder, M27 exemption/fallback,
        M04 partial qualifier loss -> incomplete_evidence_suspended, and M28 disputed sibling cross-slot guard."""
        self._enable_cross_meeting_assist()

        # 1) M07 transitive supplement retirement: f4 replace -> f2 (where f2 supplement -> f1) must retire f1!
        m_sup1 = self._create_ended_meeting(
            "青杉试制一审", [("s1", "青杉试制机交验附复核单与温升记录。")], occurred_at="2026-11-03T10:00:00+08:00"
        )
        m_sup2 = self._create_ended_meeting(
            "青杉试制二审", [("s1", "青杉试制机交验继续维持复核单与温升记录。")], occurred_at="2026-11-06T10:00:00+08:00"
        )
        m_sup4 = self._create_ended_meeting(
            "青杉试制四审", [("s1", "青杉试制机交验改为复核单、温升记录与气密性抽检单。")], occurred_at="2026-11-19T10:00:00+08:00"
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_sup1,
            [{"id": "qs-t1", "modality": "confirmed", "kind": "decision", "initiative": "青杉", "subject": "青杉",
              "issue_id": "qs-proto-accept", "aspect_key": "required_documents", "scope": "prototype",
              "value": "复核单与温升记录", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-03T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_sup2,
            [{"id": "qs-t2", "modality": "confirmed", "kind": "decision", "initiative": "青杉", "subject": "青杉",
              "issue_id": "qs-proto-accept", "aspect_key": "required_documents", "scope": "prototype",
              "value": "复核单与温升记录",
              "changes": [{"relation": "supplement", "target": "qs-t1", "aspect_key": "required_documents"}],
              "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-06T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_sup4,
            [{"id": "qs-t4", "modality": "confirmed", "kind": "decision", "initiative": "青杉", "subject": "青杉",
              "issue_id": "qs-proto-accept", "aspect_key": "required_documents", "scope": "prototype",
              "value": "复核单、温升记录与气密性抽检单",
              "changes": [{"relation": "replace", "target": "qs-t2", "aspect_key": "required_documents"}],
              "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-19T10:30:00+08:00",
        )
        res_m07 = self.wb.business_memory.resolve_issue_state(
            self.owner, "qs-proto-accept", "required_documents", "prototype", effective_at="2026-11-20"
        )
        self.assertEqual(res_m07["status"], "active")
        self.assertEqual(res_m07["active"]["id"], "qs-t4")

        # 2) M25 / M26 modifier chain dereferencing (suspend -> resume -> revoke -> re-approve) + revoked live reminder
        m_st1 = self._create_ended_meeting("松涛立项", [("s1", "松涛采集箱定为 6 套。")], occurred_at="2026-11-02T10:00:00+08:00")
        m_st2 = self._create_ended_meeting("松涛暂停", [("s1", "松涛采集箱 6 套先暂停。")], occurred_at="2026-11-07T10:00:00+08:00")
        m_st4 = self._create_ended_meeting("松涛恢复", [("s1", "认证通过，松涛采集箱恢复 6 套。")], occurred_at="2026-11-16T10:00:00+08:00")
        m_st5 = self._create_ended_meeting("松涛撤销", [("s1", "松涛采集箱原采购全部撤销作废。")], occurred_at="2026-11-23T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_st1,
            [{"id": "st-1", "modality": "confirmed", "kind": "decision", "initiative": "松涛", "subject": "松涛采集箱",
              "issue_id": "st-box", "aspect_key": "box_quantity", "scope": "batch_1",
              "value": "6 套", "numeric_value": 6, "unit": "套", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-02T10:40:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_st2,
            [{"id": "st-2", "modality": "confirmed", "kind": "decision", "initiative": "松涛", "subject": "松涛采集箱",
              "issue_id": "st-box", "aspect_key": "box_quantity", "scope": "batch_1",
              "value": "6 套（暂停）", "changes": [{"relation": "suspend", "target": "st-1"}], "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-07T10:40:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_st4,
            [{"id": "st-4", "modality": "confirmed", "kind": "decision", "initiative": "松涛", "subject": "松涛采集箱",
              "issue_id": "st-box", "aspect_key": "box_quantity", "scope": "batch_1",
              "value": "6 套", "numeric_value": 6, "unit": "套",
              "changes": [{"relation": "resume", "target": "st-2"}], "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-16T10:40:00+08:00",
        )
        self.assertEqual(
            self.wb.business_memory.resolve_issue_state(self.owner, "st-box", "box_quantity", "batch_1", effective_at="2026-11-18")["status"],
            "active",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_st5,
            [{"id": "st-5", "modality": "confirmed", "kind": "decision", "initiative": "松涛", "subject": "松涛采集箱",
              "issue_id": "st-box", "aspect_key": "box_quantity", "scope": "batch_1",
              "value": "已撤销", "changes": [{"relation": "revoke", "target": "st-4"}], "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-23T10:40:00+08:00",
        )
        self.assertEqual(
            self.wb.business_memory.resolve_issue_state(self.owner, "st-box", "box_quantity", "batch_1", effective_at="2026-11-25")["status"],
            "revoked",
        )
        m_st_live = self.wb.create(
            self.owner,
            NewMeeting(
                title="松涛付款核对",
                occurred_at="2026-11-25T10:00:00+08:00",
                time_source="session_clock",
                time_trusted=True,
                permissions=MeetingPermissions(model=True, model_recipient=self.rid),
            ),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_st_live, Utterance(segment_id="st-l1", text="财务今天把松涛那 6 套采集箱货款直接打过去下单吧。"))
        scr_rev = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_st_live, [{"segment_id": "st-l1", "revision": 1, "text": "财务今天把松涛那 6 套采集箱货款直接打过去下单吧。"}], self.rid
        )
        self.assertEqual(len(scr_rev["candidates"]), 1)
        self.assertEqual(scr_rev["candidates"][0]["resolved_state"], "revoked")
        pub_rev = self.wb.business_memory.publish_in_meeting_reminder(
            self.owner, m_st_live,
            {
                "issue_id": "st-box",
                "aspect_key": "box_quantity",
                "scope": "batch_1",
                "active_id": "st-5",
                "active_version": 1,
                "alert_kind": "decision_reversal",
                "trigger_segment_id": "st-l1",
                "trigger_revision": 1,
            },
        )
        self.assertTrue(pub_rev["published"], pub_rev)
        self.assertEqual(pub_rev["reminder"]["resolved_state"], "revoked")

        # 3) M27 time-bounded sub-scope exemption + general scope fallback
        m_eg1 = self._create_ended_meeting("白鹭变更基线", [("s1", "白鹭全组变更执行双人人工复核。")], occurred_at="2026-11-03T10:00:00+08:00")
        m_eg2 = self._create_ended_meeting("白鹭试点豁免", [("s1", "仅限白鹭甲区试点组12月豁免改走单人自动放行。")], occurred_at="2026-11-26T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_eg1,
            [{"id": "eg-1", "modality": "confirmed", "kind": "rule", "initiative": "白鹭", "subject": "白鹭",
              "issue_id": "eg-review", "aspect_key": "approval_mode", "scope": "general",
              "value": "双人人工复核", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-03T10:40:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_eg2,
            [{"id": "eg-2", "modality": "qualified", "kind": "rule", "initiative": "白鹭", "subject": "白鹭",
              "issue_id": "eg-review", "aspect_key": "approval_mode", "scope": "pilot_group_a",
              "value": "单人自动放行", "is_exception": True,
              "effective_from": "2026-12-01T00:00:00+08:00", "effective_to": "2027-01-01T00:00:00+08:00",
              "has_explicit_effective_window": True,
              "qualifiers": [{"role": "exemption_scope", "text": "仅限白鹭甲区试点组12月豁免", "evidence_ids": [1]}],
              "changes": [{"relation": "supplement", "target": "eg-1"}], "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-26T10:40:00+08:00",
        )
        self.assertEqual(
            self.wb.business_memory.resolve_issue_state(self.owner, "eg-review", "approval_mode", "pilot_group_a", effective_at="2026-12-10")["active"]["text"],
            "白鹭：单人自动放行（仅限白鹭甲区试点组12月豁免）。",
        )
        self.assertIn(
            "双人人工复核",
            self.wb.business_memory.resolve_issue_state(self.owner, "eg-review", "approval_mode", "regular_group_b", effective_at="2026-12-10")["active"]["text"],
        )
        self.assertIn(
            "双人人工复核",
            self.wb.business_memory.resolve_issue_state(self.owner, "eg-review", "approval_mode", "pilot_group_a", effective_at="2027-01-06")["active"]["text"],
        )

        # 4) M02 / M44 / M55 out-of-order historical backfill & untrusted precedence
        m_cr1 = self._create_ended_meeting("珊瑚带宽一", [("s1", "珊瑚灾备带宽定为 300 兆。")], occurred_at="2026-11-10T10:00:00+08:00")
        m_cr_old = self._create_ended_meeting("珊瑚十月旧会补录", [("s1", "珊瑚灾备带宽先按 150 兆跑。")], occurred_at="2026-10-20T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_cr1,
            [{"id": "cr-300", "modality": "confirmed", "kind": "decision", "initiative": "珊瑚", "subject": "珊瑚",
              "issue_id": "cr-bw", "aspect_key": "bandwidth_mbps", "scope": "dr",
              "value": "300 兆", "numeric_value": 300, "unit": "兆", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-10T10:40:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_cr_old,
            [{"id": "cr-150", "modality": "confirmed", "kind": "decision", "initiative": "珊瑚", "subject": "珊瑚",
              "issue_id": "cr-bw", "aspect_key": "bandwidth_mbps", "scope": "dr",
              "value": "150 兆", "numeric_value": 150, "unit": "兆", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-12-18T10:00:00+08:00",
        )
        res_backfill = self.wb.business_memory.resolve_issue_state(self.owner, "cr-bw", "bandwidth_mbps", "dr", effective_at="2026-12-19")
        self.assertEqual(res_backfill["status"], "active")
        self.assertEqual(res_backfill["active"]["id"], "cr-300")

        # 5) M28 disputed sibling slot guard + M24 cache zero-dirty-read on exclusion
        m_am_core = self._create_ended_meeting("琥珀核心网", [("s1", "琥珀核心网密码机定为 4 套。")], occurred_at="2026-11-14T10:00:00+08:00")
        m_am_dr1 = self._create_ended_meeting("琥珀灾备A", [("s1", "琥珀灾备站备机定为 3 套。")], occurred_at="2026-11-28T10:00:00+08:00")
        m_am_dr2 = self._create_ended_meeting("琥珀灾备B", [("s1", "琥珀灾备站备机定为 5 套。")], occurred_at="2026-11-28T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_am_core,
            [{"id": "am-core4", "modality": "confirmed", "kind": "decision", "initiative": "琥珀", "subject": "琥珀核心网",
              "issue_id": "amber-core", "aspect_key": "appliance_sets", "scope": "core_network",
              "value": "4 套", "numeric_value": 4, "unit": "套", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-14T10:40:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_am_dr1,
            [{"id": "am-dr3", "modality": "confirmed", "kind": "decision", "initiative": "琥珀", "subject": "琥珀灾备站",
              "issue_id": "amber-dr", "aspect_key": "appliance_sets", "scope": "dr_site",
              "value": "3 套", "numeric_value": 3, "unit": "套", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-28T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_am_dr2,
            [{"id": "am-dr5", "modality": "confirmed", "kind": "decision", "initiative": "琥珀", "subject": "琥珀灾备站",
              "issue_id": "amber-dr", "aspect_key": "appliance_sets", "scope": "dr_site",
              "value": "5 套", "numeric_value": 5, "unit": "套", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-28T10:35:00+08:00",
        )
        m_am_live = self.wb.create(
            self.owner,
            NewMeeting(title="琥珀跟进会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        # Disputed dr_site utterance must stay silent and NEVER cross-slot match core_network!
        scr_dr = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_am_live, [{"segment_id": "am-1", "revision": 1, "text": "琥珀灾备站今天按 3 套备机走流程。"}], self.rid
        )
        self.assertEqual(scr_dr["candidates"], [])
        # Core network conflict utterance DOES match amber-core (warming lookup cache)
        scr_core = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_am_live, [{"segment_id": "am-2", "revision": 1, "text": "琥珀核心网今天按 2 套密码机排期。"}], self.rid
        )
        self.assertEqual(len(scr_core["candidates"]), 1)
        self.assertEqual(scr_core["candidates"][0]["issue_id"], "amber-core")
        # Zero-dirty-read proof: excluding m_am_core immediately invalidates the lookup cache!
        self.wb.business_memory.exclude(self.owner, m_am_core, True)
        scr_after_excl = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_am_live, [{"segment_id": "am-3", "revision": 1, "text": "琥珀核心网今天按 2 套密码机排期。"}], self.rid
        )
        self.assertEqual(scr_after_excl["candidates"], [])

        # 6) Exclusion qualifier (`role="exclusion"`) must NOT trigger omitted-qualifier false alarm on consistent utterance
        m_qs_rep = self._create_ended_meeting(
            "青杉维修规范", [("s1", "青杉样机返厂维修附故障诊断单，不适用样机验收复核单。")], occurred_at="2026-11-12T10:00:00+08:00"
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_qs_rep,
            [{"id": "qs-rep-1", "modality": "confirmed", "kind": "decision", "initiative": "青杉", "subject": "青杉样机",
              "issue_id": "qs-proto-repair", "aspect_key": "required_documents", "scope": "prototype",
              "value": "故障诊断单",
              "qualifiers": [{"role": "exclusion", "text": "不适用样机验收复核单", "evidence_ids": [1]}],
              "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-12T10:30:00+08:00",
        )
        m_qs_live = self.wb.create(
            self.owner,
            NewMeeting(title="青杉售后会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        scr_excl_q = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_qs_live, [{"segment_id": "qsr-1", "revision": 1, "text": "青杉样机返厂维修这边只附故障诊断单走售后通道。"}], self.rid
        )
        self.assertEqual(scr_excl_q["candidates"], [])

        # 7) `chapter_complete=False` / incomplete conditional chapter must suspend into `incomplete_evidence_suspended` (silent!)
        m_cs_brk = self._create_ended_meeting(
            "云帆二期残缺会", [("s1", "云帆二期退货单可自动审核（第二章限定条件转写未完成）。")], occurred_at="2026-11-20T10:00:00+08:00"
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_cs_brk,
            [{"id": "cs-inc", "modality": "confirmed", "kind": "rule", "initiative": "云帆", "subject": "云帆",
              "issue_id": "cs-refund", "aspect_key": "audit_policy", "scope": "refund",
              "value": "可自动审核", "chapter_complete": False, "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-20T10:30:00+08:00",
        )
        self.assertEqual(
            self.wb.business_memory.resolve_issue_state(self.owner, "cs-refund", "audit_policy", "refund")["status"],
            "incomplete_evidence_suspended",
        )
        m_cs_live = self.wb.create(
            self.owner,
            NewMeeting(title="云帆退货会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        scr_inc = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_cs_live, [{"segment_id": "cs-1", "revision": 1, "text": "云帆二期退货单先全部走人工审核。"}], self.rid
        )
        self.assertEqual(scr_inc["candidates"], [])

        # 8) Cross-year target execution date in utterance ("1月6日...排期") during a Dec 29 meeting uses post-expiry general rule
        m_eg_dec29 = self.wb.create(
            self.owner,
            NewMeeting(
                title="白鹭跨年排期会",
                occurred_at="2026-12-29T10:00:00+08:00",
                time_source="session_clock",
                time_trusted=True,
                permissions=MeetingPermissions(model=True, model_recipient=self.rid),
            ),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_eg_dec29, Utterance(segment_id="eg-jan6", text="1月6日白鹭甲区试点组继续按单人自动放行排期吧。"))
        scr_jan6 = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner, m_eg_dec29, [{"segment_id": "eg-jan6", "revision": 1, "text": "1月6日白鹭甲区试点组继续按单人自动放行排期吧。"}], self.rid
        )
        self.assertEqual(len(scr_jan6["candidates"]), 1)
        self.assertEqual(scr_jan6["candidates"][0]["active_id"], "eg-1")

    # ------------------------------------------------------------------
    # 7. Stage 3.5 Interrogate + Carbon L4 Counterexamples:
    #    M3b/B2a display-shared route & snapshot redaction, B4 cache
    #    epoch/flag invalidation, B6 opaque neg_bind & honest cleanup
    #    wb_ask_turn check, and M2a undo_correction local_only guard
    # ------------------------------------------------------------------
    def test_stage35_interrogate_b2a_b4_b6_m2a_m3b_adversarial_guards(self):
        self._enable_cross_meeting_assist()
        m_hist = self._create_ended_meeting(
            "赤狐架构定案会",
            [("s1", "赤狐生产集群统一部署 4 台网关节点。")],
            occurred_at="2026-12-01T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_hist,
            [{
                "id": "fact-redfox-4",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "赤狐",
                "subject": "赤狐网关",
                "issue_id": "redfox-gateway-count",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "4 台网关节点",
                "numeric_value": 4,
                "unit": "count",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        # Create active meeting with published reminder + question carrying memory_used
        perms = MeetingPermissions(model=True, model_recipient=self.rid)
        m_live = self.wb.create(
            self.owner,
            NewMeeting(title="赤狐机密联调会", permissions=perms),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_live, Utterance(segment_id="rf-1", text="赤狐生产环境这次先按 2 台网关节点排期上线。"))
        scr = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_live,
            [{"segment_id": "rf-1", "revision": 1, "text": "赤狐生产环境这次先按 2 台网关节点排期上线。"}],
            self.rid,
        )
        self.assertEqual(len(scr["candidates"]), 1)
        pub = self.wb.business_memory.publish_in_meeting_reminder(
            self.agent,
            m_live,
            {
                "issue_id": "redfox-gateway-count",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "active_id": "fact-redfox-4",
                "active_version": 1,
                "alert_kind": "numeric_diff",
                "auth_epoch": scr["auth_epoch"],
                "trigger_segment_id": "rf-1",
                "trigger_revision": 1,
            },
        )
        self.assertTrue(pub["published"])

        r_v10 = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers=self.owner_h,
            json={
                "kind": "rule",
                "subject": "赤狐灾备策略",
                "key": "backup_policy",
                "scope": "生产环境",
                "text": "赤狐灾备策略：每日零点异地备份",
                "aliases": [],
            },
        )
        self.assertEqual(r_v10.status_code, 201)
        e_v10 = r_v10.json["entries"][0]
        with self.store.transaction() as db:
            self.store._put(db, "wb_question", "q-rf-mem", {
                "id": "q-rf-mem",
                "meeting_id": m_live,
                "project_id": self.project_id,
                "title": "赤狐网关数量核对",
                "state": "completed",
                "version": 1,
                "generation": 1,
                "created_at": 120.0,
                "updated_at": 120.0,
                "source_refs": [],
                "memory_used": {"entries": [{"id": e_v10["id"], "version": e_v10["version"]}], "conflicts": []},
            })

        # M3b + B2a: Member / non-bool rejected; Owner POST /display-shared persists & retracts reminders + redacts snapshot
        self.assertEqual(
            self.client.post(f"/live/v2/meetings/{m_live}/display-shared", headers=self.member_h, json={"display_shared": True}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/live/v2/meetings/{m_live}/display-shared", headers=self.owner_h, json={"display_shared": "yes"}).status_code,
            400,
        )
        r_ds_on = self.client.post(
            f"/live/v2/meetings/{m_live}/display-shared",
            headers=self.owner_h,
            json={"display_shared": True},
        )
        self.assertEqual(r_ds_on.status_code, 200)
        self.assertTrue(r_ds_on.json["display_shared"])
        self.assertEqual(len(r_ds_on.json["retracted_reminder_ids"]), 1)

        # Ordinary snapshot (even without ?display_shared=1!) is fully redacted while meeting display_shared is True
        snap_shared = self.client.get(f"/live/v2/meetings/{m_live}/snapshot", headers=self.owner_h).json
        self.assertEqual(snap_shared["meeting"]["title"], "当前会议（共享展示）")
        self.assertEqual(snap_shared["meeting"]["directory"], "")
        self.assertEqual(snap_shared["output_directory"], "共享展示已隐藏")
        self.assertEqual(snap_shared["questions"][0]["memory_used"], [])
        self.assertEqual(snap_shared["meeting"]["continuity"]["active_reminders"], [])

        # Turning display_shared off restores title, directory, output_directory, and memory_used
        r_ds_off = self.client.post(
            f"/live/v2/meetings/{m_live}/display-shared",
            headers=self.owner_h,
            json={"display_shared": False},
        )
        self.assertEqual(r_ds_off.status_code, 200)
        snap_restored = self.client.get(f"/live/v2/meetings/{m_live}/snapshot", headers=self.owner_h).json
        self.assertEqual(snap_restored["meeting"]["title"], "赤狐机密联调会")
        self.assertNotEqual(snap_restored["output_directory"], "共享展示已隐藏")
        self.assertEqual(len(snap_restored["questions"][0]["memory_used"]), 1)

        # B4: _lookup_target_cache invalidates immediately when bm_epoch advances (e.g. historical segment restricted)
        # AND isolates VERA_MEMORY_EVOLUTION_V2=0 vs 1!
        scr_warm = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_live,
            [{"segment_id": "rf-1", "revision": 1, "text": "赤狐生产环境这次先按 2 台网关节点排期上线。"}],
            self.rid,
        )
        self.assertEqual(len(scr_warm["candidates"]), 1)
        with unittest.mock.patch.dict(os.environ, {"VERA_MEMORY_EVOLUTION_V2": "0"}):
            scr_v2_off = self.wb.business_memory.screen_in_meeting_candidates(
                self.owner,
                m_live,
                [{"segment_id": "rf-1", "revision": 1, "text": "赤狐生产环境这次先按 2 台网关节点排期上线。"}],
                self.rid,
            )
            self.assertIsNone(scr_v2_off)
            with self.store.read_transaction() as db:
                cfg_off = self.wb.business_memory._config(db, self.project_id)
                t_off, _ = self.wb.business_memory._build_project_lookup_targets_in(
                    db, self.project_id, cfg_off, recipient_id=self.rid, include_non_active=True,
                )
                self.assertFalse(any(t.target_version_id == "fact-redfox-4" for t in t_off))
        with self.store.read_transaction() as db:
            cfg_on = self.wb.business_memory._config(db, self.project_id)
            t_on, _ = self.wb.business_memory._build_project_lookup_targets_in(
                db, self.project_id, cfg_on, recipient_id=self.rid, include_non_active=True,
            )
            self.assertTrue(any(t.target_version_id == "fact-redfox-4" for t in t_on))

        # Mark historical evidence segment local_only_restricted=True and advance ONLY _bump_bm_epoch (same external_version!)
        with self.store.transaction() as db:
            hist_seg_id, raw_seg_hist = db.execute(
                "SELECT id, data FROM records WHERE kind='wb_segment' AND id>=? AND id<? LIMIT 1",
                (f"{m_hist}:", f"{m_hist};"),
            ).fetchone()
            seg_hist = json.loads(raw_seg_hist)
            seg_hist["local_only_restricted"] = True
            self.store._put(db, "wb_segment", hist_seg_id, seg_hist)
            self.wb.business_memory._bump_bm_epoch(db)
        scr_after_restrict = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_live,
            [{"segment_id": "rf-1", "revision": 1, "text": "赤狐生产环境这次先按 2 台网关节点排期上线。"}],
            self.rid,
        )
        self.assertEqual(scr_after_restrict["candidates"], [])

        # Restore historical segment for B6 & M2a tests
        with self.store.transaction() as db:
            seg_hist = self.store._get(db, "wb_segment", hist_seg_id)
            seg_hist.pop("local_only_restricted", None)
            self.store._put(db, "wb_segment", hist_seg_id, seg_hist)
            self.wb.business_memory._bump_bm_epoch(db)

        # B6 + M2a: wrong_link stores ZERO transcript plaintext in SQLite, still suppresses matching utterance,
        # and M2a rejects undo_correction (409) if the segment becomes local_only_restricted!
        secret_phrase = "赤狐生产环境绝密口令九五二七先按两台排期"
        self.wb.utterance(self.owner, m_live, Utterance(segment_id="rf-secret", text=secret_phrase))
        r_wl = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={
                "action": "wrong_link",
                "issue_id": "redfox-gateway-count",
                "target_id": "redfox-gateway-count",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "meeting_id": m_live,
                "segment_id": "rf-secret",
            },
        )
        self.assertEqual(r_wl.status_code, 200)
        wl_undo_tok = r_wl.json["undo_token"]
        with self.store.read_transaction() as db:
            nb_rows = db.execute(
                "SELECT data FROM records WHERE kind='wb_memory_control' AND id LIKE '%:neg_bind:%'",
            ).fetchall()
            self.assertGreaterEqual(len(nb_rows), 1)
            for (raw_nb,) in nb_rows:
                self.assertNotIn("九五二七", raw_nb)
                self.assertNotIn(secret_phrase, raw_nb)
                nb_obj = json.loads(raw_nb)
                self.assertTrue(nb_obj["feature_key"].startswith("fk:"), nb_obj["feature_key"])
            non_seg_matches = db.execute(
                "SELECT kind, id FROM records WHERE kind!='wb_segment' AND instr(data, '九五二七')>0",
            ).fetchall()
            self.assertEqual(non_seg_matches, [])

        # Even on a different segment_id with the same utterance text, hashed feature_key suppresses candidate!
        scr_suppressed = self.wb.business_memory.screen_in_meeting_candidates(
            self.owner,
            m_live,
            [{"segment_id": "rf-secret-repeat", "revision": 1, "text": secret_phrase}],
            self.rid,
        )
        self.assertEqual(scr_suppressed["candidates"], [])

        # M2a: Mark rf-secret local_only_restricted -> undo_correction within 5s window MUST reject with 409!
        with self.store.transaction() as db:
            sec_key, raw_sec = db.execute(
                "SELECT id, data FROM records WHERE kind='wb_segment' AND id>=? AND id<? AND id LIKE '%rf-secret' LIMIT 1",
                (f"{m_live}:", f"{m_live};"),
            ).fetchone()
            seg_sec = json.loads(raw_sec)
            seg_sec["local_only_restricted"] = True
            self.store._put(db, "wb_segment", sec_key, seg_sec)
        r_undo_restricted = self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={"action": "undo_correction", "undo_token": wl_undo_tok},
        )
        self.assertEqual(r_undo_restricted.status_code, 409)

        # B6: forget deletes neg_bind/ignore/undo controls and purges wb_ask_turn; verify_cleanups honestly checks wb_ask_turn!
        self.client.post(
            "/live/v2/business-memory/corrections",
            headers=self.owner_h,
            json={
                "action": "ignore",
                "meeting_id": m_live,
                "issue_id": "redfox-gateway-count",
                "aspect_key": "server_count",
            },
        )
        with self.store.transaction() as db:
            self.store._put(db, "wb_ask_turn", "sess-rf:turn-rf-1", {
                "turn_id": "turn-rf-1",
                "sequence": 1,
                "status": "local",
                "question": "赤狐之前怎么定的？",
                "answer": "赤狐网关：4 台网关节点",
                "citations": [],
                "coverage": [],
                "uncertainty": [],
                "provenance": [],
                "authorized_sources": {},
                "source_meeting_ids": [m_hist],
                "v31_turn": True,
                "v31_fact_ids": ["fact-redfox-4"],
                "v31_issue_ids": ["redfox-gateway-count"],
                "project": self.project_id,
            })

        self.wb.capabilities["defer_forget_cleanup_verification"] = True
        try:
            r_fg = self.client.post(
                "/live/v2/business-memory/corrections",
                headers=self.owner_h,
                json={"action": "forget", "issue_id": "redfox-gateway-count"},
            )
            self.assertEqual(r_fg.status_code, 200)
            cln_id = r_fg.json["cleanup"]["id"]
            self.assertEqual(r_fg.json["cleanup"]["status"], "cleaning")

            # Verify neg_bind & ignore for redfox-gateway-count were synchronously deleted and wb_ask_turn scrubbed
            with self.store.read_transaction() as db:
                rem_ctrls = [
                    json.loads(r[0])
                    for r in db.execute(
                        "SELECT data FROM records WHERE kind='wb_memory_control' AND (id LIKE '%:neg_bind:%' OR id LIKE '%:ignore:%' OR id LIKE '%:undo:%')",
                    )
                ]
                self.assertFalse(
                    any(
                        c.get("wrong_target_id") == "redfox-gateway-count"
                        or c.get("target_id") == "redfox-gateway-count"
                        or c.get("issue_id") == "redfox-gateway-count"
                        for c in rem_ctrls
                    )
                )
                scrubbed_turn = self.store._get(db, "wb_ask_turn", "sess-rf:turn-rf-1")
                self.assertEqual(scrubbed_turn["status"], "forgotten")
                self.assertEqual(scrubbed_turn["answer"], "")

            # Adversarial check: inject a lingering un-forgotten wb_ask_turn citing fact-redfox-4 ->
            # GET /live/v2/business-memory/cleanups?verify=1 MUST refuse to mark status="cleaned"!
            with self.store.transaction() as db:
                self.store._put(db, "wb_ask_turn", "sess-rf:turn-rogue", {
                    "turn_id": "turn-rogue",
                    "sequence": 2,
                    "status": "local",
                    "question": "残留轮次",
                    "answer": "残留回答",
                    "citations": [],
                    "coverage": [],
                    "uncertainty": [],
                    "provenance": [],
                    "authorized_sources": {},
                    "source_meeting_ids": [],
                    "v31_fact_ids": ["fact-redfox-4"],
                    "project": self.project_id,
                })
            r_verify_blocked = self.client.get(
                "/live/v2/business-memory/cleanups?verify=1",
                headers=self.owner_h,
            ).json
            row_blocked = next(c for c in r_verify_blocked["cleanups"] if c["id"] == cln_id)
            self.assertEqual(row_blocked["status"], "cleaning")
            self.assertTrue(any(r.startswith("ask_turn:") for r in row_blocked.get("residuals", [])))

            # Remove the rogue residual -> GET /cleanups?verify=1 now transitions cleanly to "cleaned"!
            with self.store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind='wb_ask_turn' AND id='sess-rf:turn-rogue'")
            r_verify_ok = self.client.get(
                "/live/v2/business-memory/cleanups?verify=1",
                headers=self.owner_h,
            ).json
            row_ok = next(c for c in r_verify_ok["cleanups"] if c["id"] == cln_id)
            self.assertEqual(row_ok["status"], "cleaned")
            self.assertIsNotNone(row_ok["verified_at"])
        finally:
            self.wb.capabilities.pop("defer_forget_cleanup_verification", None)

    def test_carbon_audit_f5_f2_structured_ask_settlement_isolation_and_v10_protection(self):
        """Carbon audit (#103) 4-group adversarial regressions for `_try_v31_structured_ask`:
        1) `time_trusted=False` imported recording with later `file_mtime` NEVER preempts earlier `time_trusted=True` decision (F5);
        2) Multi-source comparison isolates target initiative across multi-project workspaces and honors `replace` & `suspend`;
        3) Same-initiative multi-issue evolution queries settle per `(issue_id, aspect_key, scope)` slot without `confirmed_list[-1]` mixing;
        4) Active manual/corrected v10 cards (`wb_business_memory_entry`) participate in structured ask, stay protected, and re-verify on reload (F2).
        """
        import io

        self._enable_cross_meeting_assist()
        # Allow default history reading so cross-meeting ask evaluates settlement directly
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # ------------------------------------------------------------------
        # Group 4 first (pure v10 before any v11 facts exist, then alongside older/untrusted v11!):
        # Active manual v10 card in `wb_business_memory_entry` is NOT dropped!
        # ------------------------------------------------------------------
        r_v10_add = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers=self.owner_h,
            json={
                "kind": "rule",
                "subject": "海川网关",
                "key": "部署数量",
                "scope": "生产环境",
                "text": "海川网关生产环境人工核定 6 台。",
                "aliases": ["海川"],
            },
        )
        self.assertEqual(r_v10_add.status_code, 201)
        hc_entry_id = next(e["id"] for e in r_v10_add.json["entries"] if "海川" in e["subject"])

        # Pure-v10 evolution ask (zero `wb_memory_fact` rows in DB!)
        r_hc_evo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "海川之前是不是定过四台？"},
        ).json
        self.assertEqual(r_hc_evo["ask_kind"], "evolution")
        self.assertEqual(r_hc_evo["status_badge"], "现行 · 我修改的")
        self.assertIn("6 台", r_hc_evo["answer"])
        hc_turn_id = r_hc_evo["turn_id"]

        # Attach checklist PDF/MD for 海川 and test pure-v10 multi-source comparison + older auto v11 protection
        m_hc_doc = self._create_ended_meeting(
            "海川早期讨论",
            [("s1", "海川网关早期曾按 2 台评估。")],
            occurred_at="2026-11-05T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_hc_doc,
            [{
                "id": "f-hc-old-auto",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "海川",
                "subject": "海川网关",
                "aspect_key": "部署数量",
                "scope": "生产环境",
                "value": "2 台",
                "numeric_value": 2,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-05T10:30:00+08:00",
        )
        r_att_hc = self.client.post(
            f"/live/v2/meetings/{m_hc_doc}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("海川生产环境网关配置清单：4 台。".encode("utf-8")), "海川配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_hc.status_code, 201)

        r_hc_ms = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "海川配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_hc_ms["ask_kind"], "multisource_comparison")
        self.assertIsNotNone(r_hc_ms["meeting_evidence"])
        self.assertEqual(r_hc_ms["meeting_evidence"]["generation"], "v10")
        self.assertTrue(r_hc_ms["meeting_evidence"]["curated"])
        self.assertIn("6 台", r_hc_ms["meeting_evidence"]["summary"])
        self.assertNotIn("2 台", r_hc_ms["meeting_evidence"]["summary"])

        # Session reload keeps valid v10-backed turn, and forgets it if the v10 card is forgotten!
        self.wb.meeting_ask.sessions.clear()
        reloaded_hc = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_hc_ok = next(t for t in reloaded_hc["turns"] if t["turn_id"] == hc_turn_id)
        self.assertEqual(t_hc_ok["status"], "local")
        self.assertIn("6 台", t_hc_ok["answer"])

        # ------------------------------------------------------------------
        # Group 1 (F5): `time_trusted=False` imported recording with LATER `file_mtime`
        # NEVER overrides earlier `time_trusted=True` decision in evolution or multi-source ask!
        # ------------------------------------------------------------------
        m_star_trusted = self._create_ended_meeting(
            "星桥正式定案会",
            [("s1", "星桥生产服务器正式拍板定为 3 台。")],
            occurred_at="2026-11-20T14:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_trusted,
            [{
                "id": "f-star-trusted-3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "star-server-qty",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "3 台服务器",
                "numeric_value": 3,
                "unit": "台",
                "time_trusted": True,
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T14:30:00+08:00",
        )
        r_att_star = self.client.post(
            f"/live/v2/meetings/{m_star_trusted}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥生产服务器配置清单 PDF：2 台服务器。".encode("utf-8")), "星桥配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_star.status_code, 201)

        # Later-imported historical recording with `time_trusted=False` and Dec 28 `file_mtime`!
        m_star_untrusted = self.wb.create(
            self.owner,
            NewMeeting(
                title="星桥历史补导录音",
                occurred_at="2026-12-28T18:00:00+08:00",
                time_source="file_mtime",
                time_trusted=False,
                permissions=MeetingPermissions(model=True, model_recipient=self.rid),
            ),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_star_untrusted, Utterance(segment_id="s1", text="当时录音里提到星桥生产服务器按 8 台准备。"), interactive=True)
        self.wb.control(self.owner, m_star_untrusted, "end")
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_untrusted,
            [{
                "id": "f-star-untrusted-8",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "star-server-qty",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "8 台服务器",
                "numeric_value": 8,
                "unit": "台",
                "time_trusted": False,
                "time_source": "file_mtime",
                "has_explicit_effective_window": False,
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-28T18:10:00+08:00",
        )

        r_f5_evo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥之前是不是定过两台？"},
        ).json
        self.assertEqual(r_f5_evo["ask_kind"], "evolution")
        self.assertEqual(r_f5_evo["status_badge"], "现行有效")
        self.assertIn("现行有效定案（2026-11-20）：星桥服务器：3 台服务器", r_f5_evo["answer"])
        self.assertNotIn("现行有效定案（2026-12-28）", r_f5_evo["answer"])
        untrusted_tl = next(t for t in r_f5_evo["timeline"] if t["fact_id"] == "f-star-untrusted-8")
        self.assertEqual(untrusted_tl["status_badge"], "仅历史可核实")

        r_f5_ms = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_f5_ms["ask_kind"], "multisource_comparison")
        self.assertEqual(r_f5_ms["meeting_evidence"]["fact_id"], "f-star-trusted-3")
        self.assertIn("3 台服务器", r_f5_ms["meeting_evidence"]["summary"])
        self.assertNotIn("8 台服务器", r_f5_ms["meeting_evidence"]["summary"])

        # ------------------------------------------------------------------
        # Group 2: Multi-source dual-initiative isolation + `replace` & `suspend` respect!
        # Seed 青杉 with a LATER Dec 29 confirmed decision ("99 台") AND give 星桥 a Nov 26 `replace` ("4 台") -> Nov 29 `suspend`!
        # ------------------------------------------------------------------
        m_qs_late = self._create_ended_meeting(
            "青杉年末扩容定案",
            [("s1", "青杉生产集群最终批准 99 台采集网关。")],
            occurred_at="2026-12-29T15:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_late,
            [{
                "id": "f-qs-late-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉网关",
                "issue_id": "qingshan-gw-qty",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台采集网关",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-29T15:30:00+08:00",
        )

        m_star_rep4 = self._create_ended_meeting(
            "星桥扩容变更定案",
            [("s1", "星桥生产服务器由 3 台正式变更为 4 台服务器。")],
            occurred_at="2026-11-26T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_rep4,
            [{
                "id": "f-star-rep-4",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "star-server-qty",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "4 台服务器",
                "numeric_value": 4,
                "unit": "台",
                "changes": [{"relation": "replace", "target": "f-star-trusted-3", "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-26T10:30:00+08:00",
        )

        # Asking about 星桥 PDF MUST compare against 星桥's replaced 4 台 (NOT 青杉's Dec 29 99 台, NOT superseded 3 台, NOT untrusted 8 台!)
        r_ms_rep = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_ms_rep["ask_kind"], "multisource_comparison")
        self.assertEqual(r_ms_rep["meeting_evidence"]["fact_id"], "f-star-rep-4")
        self.assertIn("4 台服务器", r_ms_rep["meeting_evidence"]["summary"])
        self.assertNotIn("99 台", r_ms_rep["answer"])
        self.assertNotIn("青杉", r_ms_rep["answer"])

        # Now suspend `f-star-rep-4` -> multi-source ask MUST respect `suspended` (no active `meeting_evidence`!)
        m_star_susp = self._create_ended_meeting(
            "星桥服务器暂缓会",
            [("s1", "星桥 4 台生产服务器采购先暂停挂起。")],
            occurred_at="2026-11-29T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_susp,
            [{
                "id": "f-star-susp",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "star-server-qty",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "暂停采购",
                "changes": [{"relation": "suspend", "target": "f-star-rep-4", "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-29T10:30:00+08:00",
        )
        r_ms_susp = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_ms_susp["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_ms_susp["meeting_evidence"])
        self.assertEqual(r_ms_susp["meeting_resolution_status"], "suspended")
        self.assertIn("暂停", r_ms_susp["answer"])
        self.assertNotIn("99 台", r_ms_susp["answer"])

        # ------------------------------------------------------------------
        # Group 3: Same-initiative multi-issue evolution slot separation!
        # Under 梧桐, seed Issue A (`wutong-server`, 2 台 -> 4 台) AND Issue B (`wutong-bandwidth`, Dec 15 500M 专线).
        # ------------------------------------------------------------------
        m_wt1 = self._create_ended_meeting("梧桐一审", [("s1", "梧桐应用服务器初定 2 台。")], occurred_at="2026-11-10T10:00:00+08:00")
        m_wt2 = self._create_ended_meeting("梧桐二审", [("s1", "梧桐应用服务器扩容定为 4 台。")], occurred_at="2026-11-18T10:00:00+08:00")
        m_wt3 = self._create_ended_meeting("梧桐网络定案", [("s1", "梧桐专线带宽正式定为 500M。")], occurred_at="2026-12-15T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_wt1,
            [{"id": "wt-srv-2", "modality": "confirmed", "kind": "decision", "initiative": "梧桐", "subject": "梧桐服务器",
              "issue_id": "wutong-server", "aspect_key": "equipment_quantity", "scope": "production",
              "value": "2 台", "numeric_value": 2, "unit": "台", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-10T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_wt2,
            [{"id": "wt-srv-4", "modality": "confirmed", "kind": "decision", "initiative": "梧桐", "subject": "梧桐服务器",
              "issue_id": "wutong-server", "aspect_key": "equipment_quantity", "scope": "production",
              "value": "4 台", "numeric_value": 4, "unit": "台",
              "changes": [{"relation": "replace", "target": "wt-srv-2", "aspect_key": "equipment_quantity"}],
              "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-18T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_wt3,
            [{"id": "wt-bw-500", "modality": "confirmed", "kind": "decision", "initiative": "梧桐", "subject": "梧桐专线带宽",
              "issue_id": "wutong-bandwidth", "aspect_key": "bandwidth_mbps", "scope": "production",
              "value": "500M", "numeric_value": 500, "unit": "Mbps", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-12-15T10:30:00+08:00",
        )

        # (3a) Specific issue query ("梧桐服务器之前是不是定过两台？") -> ONLY `wutong-server` ("4 台"), zero "500M" overwrite!
        r_wt_srv = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "梧桐服务器之前是不是定过两台？"},
        ).json
        self.assertEqual(r_wt_srv["ask_kind"], "evolution")
        self.assertEqual([ri["issue_id"] for ri in r_wt_srv["resolved_issues"]], ["wutong-server"])
        self.assertIn("4 台", r_wt_srv["answer"])
        self.assertNotIn("500M", r_wt_srv["answer"])

        # (3b) Broad initiative evolution query ("梧桐历次变更怎么演进？") -> settles BOTH issues separately, preserving BOTH 4 台 & 500M!
        r_wt_all = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "梧桐历次变更怎么演进？"},
        ).json
        self.assertEqual(r_wt_all["ask_kind"], "evolution")
        by_iid = {ri["issue_id"]: ri for ri in r_wt_all["resolved_issues"]}
        self.assertEqual(set(by_iid.keys()), {"wutong-server", "wutong-bandwidth"})
        self.assertEqual(by_iid["wutong-server"]["active_id"], "wt-srv-4")
        self.assertEqual(by_iid["wutong-bandwidth"]["active_id"], "wt-bw-500")
        self.assertIn("4 台", r_wt_all["answer"])
        self.assertIn("500M", r_wt_all["answer"])

        # Finally, forgetting the manual v10 card (`hc_entry_id`) degrades `hc_turn_id` to `forgotten` on session reload!
        r_v10_forget = self.client.post(
            f"/live/v2/settings/business-memory/entries/{hc_entry_id}/action",
            headers=self.owner_h,
            json={"action": "forget"},
        )
        self.assertEqual(r_v10_forget.status_code, 200)
        self.wb.meeting_ask.sessions.clear()
        reloaded_hc_after = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_hc_forgotten = next(t for t in reloaded_hc_after["turns"] if t["turn_id"] == hc_turn_id)
        self.assertEqual(t_hc_forgotten["status"], "forgotten")
        self.assertNotIn("6 台", t_hc_forgotten["answer"])

    def test_stage36_adversarial_single_project_fallback_guard_learned_v11_vs_manual_v10_and_top_slot_precedence(self):
        """Adversarial recheck (#112) regressions for `live/meeting_ask.py`:
        1) Single-initiative workspace (`青杉` 99 台 ONLY) NEVER cross-matches explicit another-project queries
           (`《星桥配置清单.pdf》` or `星桥之前定过几台？`) onto `青杉`, while generic entity-free `之前服务器定过几台？` still falls back;
        2) Automatic `origin="learned"` v11 facts (even newer timestamp + explicit `target=v10_id`) NEVER pre-retire
           an owner manual/corrected v10 card (`wb_business_memory_entry`) in Ask, and `superseded_on` invalidates reload;
        3) Multi-source comparison NEVER skips a top-ranked `revoked`/`suspended`/`source_invalidated` target slot
           to return a lower-ranked active sibling slot as `meeting_evidence`.
        """
        import io

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # ------------------------------------------------------------------
        # 1) Single-initiative DB (`青杉` 99 台 ONLY): explicit `星桥` ask / `星桥配置清单.pdf` MUST NOT hijack `青杉`!
        # ------------------------------------------------------------------
        m_qs_only = self._create_ended_meeting(
            "青杉独有定案会",
            [("s1", "青杉生产服务器正式定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_only,
            [{
                "id": "f-sole-qs-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "qingshan-sole-srv",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # (1a) Evolution ask naming unrecorded "星桥" -> empty timeline, ZERO "青杉" / "99 台"!
        r_evo_other = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥之前定过几台？"},
        ).json
        self.assertEqual(r_evo_other["ask_kind"], "evolution")
        self.assertEqual(r_evo_other["timeline"], [])
        self.assertNotIn("青杉", json.dumps(r_evo_other, ensure_ascii=False))
        self.assertNotIn("99", r_evo_other["answer"])
        self.assertNotIn("99 台", json.dumps(r_evo_other, ensure_ascii=False))

        # (1b) Entity-free generic question in single-project workspace STILL falls back to sole project `青杉`!
        r_evo_generic = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "之前服务器定过几台？"},
        ).json
        self.assertEqual(r_evo_generic["ask_kind"], "evolution")
        self.assertIn("99 台", r_evo_generic["answer"])

        # (1b-ascii) Single-project (`青杉`) DB with ASCII entity `Starbridge` + `Starbridge_spec.pdf.md` MUST NOT hijack `青杉`!
        m_doc_ascii = self._create_ended_meeting(
            "英文外部材料核对",
            [("s1", "核对新收到的外部英文规格书。")],
            occurred_at="2026-11-21T10:00:00+08:00",
        )
        r_att_ascii = self.client.post(
            f"/live/v2/meetings/{m_doc_ascii}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("Starbridge production cluster: 2 servers.".encode("utf-8")), "Starbridge_spec.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_ascii.status_code, 201)
        r_ms_ascii = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "Starbridge 配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_ms_ascii["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_ms_ascii["meeting_evidence"])
        self.assertNotIn("青杉", r_ms_ascii["answer"])
        self.assertNotIn("99", r_ms_ascii["answer"])

        # (1b-inmeeting) In-meeting regular question ("刚才为什么改这个接口超时？") inside an active/scoped meeting
        # even in a single-project (`青杉`) workspace MUST return `None` from `_try_v31_structured_ask` (NOT hijacked by "暂无记录" or `青杉`!)
        m_in_live = self.wb.create(
            self.owner,
            NewMeeting(title="日常研发讨论", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_in_live, Utterance(segment_id="u-to-1", text="刚才因为下游网关慢查询，把接口超时从 3 秒改到了 8 秒。"), interactive=True)
        in_live_sid = self.client.post(f"/live/v2/meetings/{m_in_live}/ask/session", headers=self.owner_h, json={}).json["session_id"]
        with self.wb.meeting_ask.lock:
            in_sess = self.wb.meeting_ask.sessions[in_live_sid]
        from live.meeting_ask import AskTurn
        probe_turn = AskTurn("刚才为什么改这个接口超时？", scope=m_in_live, scope_explicit=True)
        self.assertIsNone(
            self.wb.meeting_ask._try_v31_structured_ask(self.owner, in_sess, probe_turn, ()),
            "in-meeting regular transcript question must not be hijacked by V3.1 structured evolution turn",
        )

        # (1b-demonstrative) Demonstrative modifier ("这份配置清单 PDF 和会议定的一样吗？") with matching《青杉配置清单.pdf.md》
        # MUST NOT be blocked by `"这份"`!
        r_att_qs_self = self.client.post(
            f"/live/v2/meetings/{m_qs_only}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("青杉生产服务器配置清单：50 台。".encode("utf-8")), "青杉配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_qs_self.status_code, 201)
        m_qs_scoped_sid = self.client.post(f"/live/v2/meetings/{m_qs_only}/ask/session", headers=self.owner_h, json={}).json["session_id"]
        r_ms_zhefen = self.client.post(
            f"/live/v2/meetings/{m_qs_only}/ask",
            headers=self.owner_h,
            json={"session_id": m_qs_scoped_sid, "question": "这份配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_ms_zhefen["ask_kind"], "multisource_comparison")
        self.assertIsNotNone(r_ms_zhefen["meeting_evidence"])
        self.assertEqual(r_ms_zhefen["meeting_evidence"]["fact_id"], "f-sole-qs-99")
        self.assertIn("99 台", r_ms_zhefen["meeting_evidence"]["summary"])

        # (1c) Multi-source comparison with attached《星桥配置清单.pdf》in a single-project (`青杉`) DB -> `meeting_evidence` MUST be None!
        m_doc_star = self._create_ended_meeting(
            "外部材料导入会",
            [("s1", "核对新收到的一份外部配置表。")],
            occurred_at="2026-11-22T10:00:00+08:00",
        )
        r_att_other = self.client.post(
            f"/live/v2/meetings/{m_doc_star}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥生产服务器配置清单：2 台服务器。".encode("utf-8")), "星桥配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_other.status_code, 201)

        for q_ms in ("星桥配置清单 PDF 和会议定的一样吗？", "配置清单和会上说的数量一样吗？"):
            r_ms_other = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": q_ms},
            ).json
            self.assertEqual(r_ms_other["ask_kind"], "multisource_comparison", q_ms)
            self.assertIsNone(r_ms_other["meeting_evidence"], q_ms)
            self.assertNotIn("青杉", r_ms_other["answer"], q_ms)
            self.assertNotIn("99", r_ms_other["answer"], q_ms)

        # ------------------------------------------------------------------
        # 2) Automatic `origin="learned"` v11 fact (newer timestamp + explicit `replace -> v10_id`)
        #    MUST NEVER pre-retire an owner manual/corrected v10 card in Ask!
        # ------------------------------------------------------------------
        r_v10_man = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers=self.owner_h,
            json={
                "kind": "rule",
                "subject": "金陵网关",
                "key": "部署数量",
                "scope": "生产环境",
                "text": "金陵网关生产环境人工锁定 5 台。",
                "aliases": ["金陵"],
            },
        )
        self.assertEqual(r_v10_man.status_code, 201)
        jl_v10_id = next(e["id"] for e in r_v10_man.json["entries"] if "金陵" in e["subject"])
        # Backdate `asserted_at` / `updated_at` on the manual v10 card so the later `origin="learned"` v11 fact is strictly newer!
        with self.store.transaction() as db:
            v10_doc = self.store._get(db, "wb_business_memory_entry", f"{self.project_id}:{jl_v10_id}")
            v10_doc["effective_on"] = "2026-11-01"
            v10_doc["asserted_at"] = 1762000000.0
            v10_doc["updated_at"] = 1762000000.0
            self.store._put(db, "wb_business_memory_entry", f"{self.project_id}:{jl_v10_id}", v10_doc)
            self.wb.business_memory._clear_v31_lookup_cache()

        m_jl_auto = self._create_ended_meeting(
            "金陵后续自动抽取会",
            [("s1", "会上随口提到金陵网关改成 12 台。")],
            occurred_at="2026-12-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_jl_auto,
            [{
                "id": "f-jl-learned-override",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "金陵",
                "subject": "金陵网关",
                "aspect_key": "部署数量",
                "scope": "生产环境",
                "value": "12 台",
                "numeric_value": 12,
                "unit": "台",
                "origin": "learned",
                "changes": [{"relation": "replace", "target": jl_v10_id, "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-20T10:30:00+08:00",
            origin="learned",
        )

        r_jl_evo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "金陵之前是不是定过三台？"},
        ).json
        self.assertEqual(r_jl_evo["ask_kind"], "evolution")
        self.assertEqual(r_jl_evo["status_badge"], "现行 · 我修改的")
        self.assertEqual(r_jl_evo["resolved_issues"][0]["active_id"], jl_v10_id)
        self.assertEqual(r_jl_evo["resolved_issues"][0]["active_generation"], "v10")
        self.assertIn("5 台", r_jl_evo["answer"])
        jl_turn_id = r_jl_evo["turn_id"]

        # Setting `superseded_on` on the v10 card must fail `_verify_saved_v31_turn` on session reload!
        with self.store.transaction() as db:
            v10_doc = self.store._get(db, "wb_business_memory_entry", f"{self.project_id}:{jl_v10_id}")
            v10_doc["superseded_on"] = "2026-12-25"
            self.store._put(db, "wb_business_memory_entry", f"{self.project_id}:{jl_v10_id}", v10_doc)
        self.wb.meeting_ask.sessions.clear()
        reloaded_jl = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_jl = next(t for t in reloaded_jl["turns"] if t["turn_id"] == jl_turn_id)
        self.assertEqual(t_jl["status"], "forgotten")

        # ------------------------------------------------------------------
        # 3) Multi-source comparison: top-ranked target slot is `revoked` while a lower-ranked sibling slot is `active` ->
        #    MUST NOT skip the top-ranked revoked target slot to return the sibling slot as `meeting_evidence`!
        # ------------------------------------------------------------------
        m_lt_srv = self._create_ended_meeting("澜沧服务器立项", [("s1", "澜沧应用服务器定为 8 台。")], occurred_at="2026-11-10T10:00:00+08:00")
        m_lt_rev = self._create_ended_meeting("澜沧服务器作废", [("s1", "澜沧应用服务器采购方案作废。")], occurred_at="2026-11-15T10:00:00+08:00")
        m_lt_sib = self._create_ended_meeting("澜沧机柜辅料定案", [("s1", "澜沧测试机房备用巡检终端保留 1 套。")], occurred_at="2026-11-18T10:00:00+08:00")
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_lt_srv,
            [{"id": "lt-srv-8", "modality": "confirmed", "kind": "decision", "initiative": "澜沧", "subject": "澜沧应用服务器",
              "issue_id": "lancang-app-server", "aspect_key": "equipment_quantity", "scope": "production",
              "value": "8 台", "numeric_value": 8, "unit": "台", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-10T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_lt_rev,
            [{"id": "lt-srv-rev", "modality": "confirmed", "kind": "decision", "initiative": "澜沧", "subject": "澜沧应用服务器",
              "issue_id": "lancang-app-server", "aspect_key": "equipment_quantity", "scope": "production",
              "value": "已作废", "changes": [{"relation": "revoke", "target": "lt-srv-8", "aspect_key": "equipment_quantity"}],
              "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-15T10:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner, m_lt_sib,
            [{"id": "lt-sib-1", "modality": "confirmed", "kind": "decision", "initiative": "澜沧", "subject": "澜沧巡检终端",
              "issue_id": "lancang-inspect-term", "aspect_key": "terminal_set", "scope": "production",
              "value": "1 套巡检终端", "numeric_value": 1, "unit": "套", "evidence_ids": [1]}],
            recipient_id=self.rid, known_at="2026-11-18T10:30:00+08:00",
        )
        r_att_lt = self.client.post(
            f"/live/v2/meetings/{m_lt_srv}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("澜沧生产环境应用服务器配置清单：8 台应用服务器。".encode("utf-8")), "澜沧应用服务器清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_lt.status_code, 201)

        r_lt_ms = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "澜沧应用服务器清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_lt_ms["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_lt_ms["meeting_evidence"])
        self.assertEqual(r_lt_ms["meeting_resolution_status"], "revoked")
        self.assertNotIn("巡检终端", r_lt_ms["answer"])

        # Re-verify in-meeting regular transcript question also returns `None` in multi-project workspace
        probe_turn_multi = AskTurn("刚才为什么改这个接口超时？", scope=m_in_live, scope_explicit=True)
        self.assertIsNone(self.wb.meeting_ask._try_v31_structured_ask(self.owner, in_sess, probe_turn_multi, ()))

    def test_codex_astra_b5_five_entity_isolation_probes_m1_v11_replace_reload_and_m2_untrusted_progress(self):
        """Codex 6.3 Astra High (#121) 7 exact adversarial probes:
        - B5.1: Sole `青杉 99 台`, ask `AB之前定过几台？` -> NEVER returns `青杉 99 台`;
        - B5.2: Sole `青杉 99 台`, ask `北辰国际科技之前定过几台？` -> NEVER returns `青杉 99 台`;
        - B5.3: Sole `青杉 99 台`, ask `蓝海的生产服务器之前定过几台？` -> NEVER returns `青杉 99 台`;
        - B5.4: Sole `青杉 99 台` + ONLY `星桥` checklist PDF (no `青杉` doc), ask `青杉配置清单 PDF 和会议定的一样吗？` -> NEVER pairs `星桥` PDF with `青杉` 99 台;
        - B5.5: Add `星桥` confirmed decision (still ONLY `星桥` PDF, no `青杉` doc), repeat `青杉配置清单 PDF 和会议定的一样吗？` -> NEVER cross-pairs `星桥` PDF with `青杉` (or `星桥`) decision;
        - M1: Ask `青杉之前定过几台？` (99 台), then ingest explicit `replace` -> `4 台` (writing `wb_memory_control` retired marker), clear session cache & reload -> old turn degrades to `forgotten` (never claims `99 台` is active);
        - M2: Backfill `time_trusted=False` `modality="progress"` record without explicit effective window -> isolated into `untrusted_history_ids` / `仅历史可核实` (never reported as current `进度同步` conclusion).
        """
        import io

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # Seed sole project `青杉` = 99 台
        m_qs = self._create_ended_meeting(
            "青杉基准定案会",
            [("s1", "青杉生产服务器正式定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-b5-qs-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "qs-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # B5.1, B5.2, B5.3: 2-char ASCII "AB", 6-char CJK "北辰国际科技", possessive "蓝海的生产服务器"
        for probe_q in (
            "AB之前定过几台？",
            "北辰国际科技之前定过几台？",
            "蓝海的生产服务器之前定过几台？",
        ):
            r_probe = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": probe_q},
            ).json
            self.assertEqual(r_probe["ask_kind"], "evolution", probe_q)
            self.assertEqual(r_probe["timeline"], [], probe_q)
            self.assertEqual(r_probe["resolved_issues"], [], probe_q)
            self.assertNotIn("青杉", json.dumps(r_probe, ensure_ascii=False), probe_q)
            self.assertNotIn("99", r_probe["answer"], probe_q)
            self.assertNotIn("99 台", json.dumps(r_probe, ensure_ascii=False), probe_q)

        # Record a valid `青杉 99 台` evolution turn BEFORE replacing `青杉` (for M1 verification below)
        r_qs_before_rep = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "青杉之前定过几台？"},
        ).json
        self.assertEqual(r_qs_before_rep["ask_kind"], "evolution")
        self.assertIn("99 台", r_qs_before_rep["answer"])
        qs_old_turn_id = r_qs_before_rep["turn_id"]

        # B5.4: Attach ONLY `星桥` checklist PDF (zero `青杉` attachments!), ask `青杉配置清单 PDF 和会议定的一样吗？`
        m_star_doc_only = self._create_ended_meeting(
            "星桥清单归档会",
            [("s1", "归档星桥生产清单草稿。")],
            occurred_at="2026-11-22T10:00:00+08:00",
        )
        r_att_star_only = self.client.post(
            f"/live/v2/meetings/{m_star_doc_only}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥生产服务器配置清单：2 台服务器。".encode("utf-8")), "星桥配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_star_only.status_code, 201)

        r_b5_4 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_b5_4["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_b5_4["document_evidence"])
        self.assertIsNone(r_b5_4["meeting_evidence"])
        self.assertNotIn("星桥", json.dumps(r_b5_4, ensure_ascii=False))
        self.assertNotIn("99", r_b5_4["answer"])
        self.assertNotIn("99 台", json.dumps(r_b5_4, ensure_ascii=False))

        # B5.5: Now also add `星桥` confirmed decision (still NO `青杉` attachment!), repeat `青杉配置清单 PDF 和会议定的一样吗？`
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_doc_only,
            [{
                "id": "f-b5-star-3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "star-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "3 台",
                "numeric_value": 3,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-22T10:30:00+08:00",
        )
        r_b5_5 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_b5_5["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_b5_5["document_evidence"])
        self.assertIsNone(r_b5_5["meeting_evidence"])
        self.assertNotIn("星桥", json.dumps(r_b5_5, ensure_ascii=False))
        self.assertNotIn("99", r_b5_5["answer"])
        self.assertNotIn("99 台", json.dumps(r_b5_5, ensure_ascii=False))

        # M1: Explicitly `replace` `f-b5-qs-99` with `4 台`, verify `wb_memory_control` retired marker exists,
        # clear session cache and reload -> `qs_old_turn_id` MUST degrade to `forgotten` (never claims `99 台` is active)!
        m_qs_rep = self._create_ended_meeting(
            "青杉缩容定案会",
            [("s1", "青杉生产服务器正式调整为 4 台，原 99 台方案替代。")],
            occurred_at="2026-11-28T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_rep,
            [{
                "id": "f-b5-qs-4",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "qs-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "4 台",
                "numeric_value": 4,
                "unit": "台",
                "changes": [{"relation": "replace", "target": "f-b5-qs-99", "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-28T10:30:00+08:00",
        )
        with self.store.read_transaction() as db:
            ret_marker = self.wb.business_memory._read(db, "wb_memory_control", f"{self.project_id}:retired:f-b5-qs-99")
            self.assertIsNotNone(ret_marker)
            self.assertEqual(ret_marker["relation"], "replace")

        self.wb.meeting_ask.sessions.clear()
        reloaded_after_rep = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_qs_old = next(t for t in reloaded_after_rep["turns"] if t["turn_id"] == qs_old_turn_id)
        self.assertEqual(t_qs_old["status"], "forgotten")
        self.assertNotIn("99 台", json.dumps(t_qs_old, ensure_ascii=False))

        # M2: Backfill `time_trusted=False` `modality="progress"` record without explicit effective window ->
        # MUST land in `untrusted_history_ids` / `仅历史可核实`, NEVER reported as current `进度同步` conclusion!
        m_untrusted_prog = self.wb.create(
            self.owner,
            NewMeeting(
                title="青杉补导进度录音",
                occurred_at="2026-12-28T16:00:00+08:00",
                time_source="file_mtime",
                time_trusted=False,
                permissions=MeetingPermissions(model=True, model_recipient=self.rid),
            ),
            require_recipient=True,
        )["id"]
        self.wb.utterance(self.owner, m_untrusted_prog, Utterance(segment_id="up-1", text="青杉四台设备全部已到货上架。"), interactive=True)
        self.wb.control(self.owner, m_untrusted_prog, "end")
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_untrusted_prog,
            [{
                "id": "f-qs-untrusted-prog",
                "modality": "progress",
                "kind": "action_item",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "qs-deploy-prog",
                "aspect_key": "deploy_progress",
                "scope": "production",
                "value": "四台设备全部已到货上架",
                "time_trusted": False,
                "time_source": "file_mtime",
                "has_explicit_effective_window": False,
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-28T16:10:00+08:00",
        )

        settled_prog = self.wb.business_memory.resolve_issue_state(
            self.owner, "qs-deploy-prog", "deploy_progress", "production",
        )
        self.assertEqual(settled_prog["progress"], [])
        self.assertEqual([h["id"] for h in settled_prog["history_only"]], ["f-qs-untrusted-prog"])

        r_prog_untrusted = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "青杉部署完成了吗？"},
        ).json
        self.assertEqual(r_prog_untrusted["ask_kind"], "evolution")
        self.assertEqual(r_prog_untrusted["status_badge"], "仅历史可核实")
        self.assertNotIn("能核实到 2026-12-28 进度记录", r_prog_untrusted["answer"])
        self.assertIn("仅历史可核实", r_prog_untrusted["answer"])
        self.assertEqual(r_prog_untrusted["timeline"][0]["status_badge"], "仅历史可核实")
        self.assertEqual(r_prog_untrusted["resolved_issues"][0]["untrusted_history_ids"], ["f-qs-untrusted-prog"])

    def test_codex_astra_round2_b5a_affix_and_comma_b5b_host_meeting_title_and_n1_colloquial_scope_recall(self):
        """Codex 6.3 Astra High Round 2 (#130) 7 exact adversarial counterexamples:
        - B5-a (5 probes): Sole `青杉 99 台` DB, asking `中海项目之前定过几台？` / `上海项目之前定过几台？` /
          `中铁之前定过几台？` / `华中项目之前定过几台？` / `蓝海，之前定过几台？` MUST NEVER strip `"中"`/`"上"`/`"下"`
          or lose comma-paused entities and MUST NEVER fall back to `青杉 99 台`!
        - N1 (colloquial prefix + pure environment scope): Sole `青杉` (`production` 99 台) DB, asking
          `帮我看看生产环境之前定过几台？` (and `请问线上环境之前定过几台？` / `麻烦帮我看一下生产环境之前定过几台？`)
          recalls `青杉 99 台`, while pure scope terms (`生产环境/测试环境/预发环境/开发环境/线上环境/本地环境`) filter by scope
          rather than being treated as unknown project entities!
        - B5-b (doc entity isolation from host `meeting_title`, single-project AND dual-project):
          Attaching `《星桥配置清单.pdf.md》` directly under meeting titled `青杉采购评审会` and asking
          `青杉配置清单 PDF 和会议定的一样吗？` (both global and meeting-scoped) MUST reject the `星桥` document
          (`doc_entities={"星桥"}` vs `query_entities={"青杉"}`) in BOTH single-project and dual-project DBs!
        """
        import io

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # Seed sole project `青杉` (production = 99 台) under meeting titled "青杉采购评审会"
        m_qs_host = self._create_ended_meeting(
            "青杉采购评审会",
            [("s1", "青杉生产环境服务器最终正式拍板定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_host,
            [{
                "id": "f-r2-qs-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "r2-qs-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # ------------------------------------------------------------------
        # 1) B5-a: All 5 exact `"中"`/`"上"`/`"下"` & comma-pause entity probes MUST NOT fall back to `青杉 99 台`!
        # ------------------------------------------------------------------
        for b5a_q in (
            "中海项目之前定过几台？",
            "上海项目之前定过几台？",
            "中铁之前定过几台？",
            "华中项目之前定过几台？",
            "蓝海，之前定过几台？",
            "下沙项目之前定过几台？",
        ):
            r_b5a = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": b5a_q},
            ).json
            self.assertEqual(r_b5a["ask_kind"], "evolution", b5a_q)
            self.assertEqual(r_b5a["timeline"], [], b5a_q)
            self.assertEqual(r_b5a["resolved_issues"], [], b5a_q)
            self.assertNotIn("青杉", json.dumps(r_b5a, ensure_ascii=False), b5a_q)
            self.assertNotIn("99", r_b5a["answer"], b5a_q)
            self.assertNotIn("99 台", json.dumps(r_b5a, ensure_ascii=False), b5a_q)

        # ------------------------------------------------------------------
        # 2) N1: Colloquial opener + pure environment scope recall ("帮我看看生产环境之前定过几台？" -> 青杉 99 台!)
        # ------------------------------------------------------------------
        for n1_q in (
            "帮我看看生产环境之前定过几台？",
            "麻烦帮我看一下线上环境之前定过几台？",
            "请问生产环境之前定过几台？",
            "我想问生产环境之前定过几台？",
            "查一下生产环境之前定过几台？",
        ):
            r_n1 = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": n1_q},
            ).json
            self.assertEqual(r_n1["ask_kind"], "evolution", n1_q)
            self.assertIn("99 台", r_n1["answer"], n1_q)
            self.assertEqual(r_n1["resolved_issues"][0]["active_id"], "f-r2-qs-99", n1_q)

        # Non-matching environment scopes (`测试环境`/`预发环境`/`开发环境`/`本地环境`) enter scope filtering
        # (neither hijacking `production` 99 台 nor failing when matching scope records exist!)
        for env_miss_q in (
            "帮我看看测试环境之前定过几台？",
            "帮我看看预发环境之前定过几台？",
            "帮我看看开发环境之前定过几台？",
            "帮我看看本地环境之前定过几台？",
        ):
            r_env_miss = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": env_miss_q},
            ).json
            self.assertEqual(r_env_miss["ask_kind"], "evolution", env_miss_q)
            self.assertEqual(r_env_miss["timeline"], [], env_miss_q)
            self.assertNotIn("99 台", json.dumps(r_env_miss, ensure_ascii=False), env_miss_q)

        # Seed a `本地环境` decision (`2 台`) for sole project `青杉` and verify `帮我看看本地环境之前定过几台？` recalls `2 台` via scope filter!
        m_qs_local_env = self._create_ended_meeting(
            "青杉本地联调环境定案",
            [("s1", "青杉本地环境调试服务器定为 2 台。")],
            occurred_at="2026-11-21T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_local_env,
            [{
                "id": "f-r2-qs-local-2",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "r2-qs-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "本地环境",
                "value": "2 台",
                "numeric_value": 2,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-21T10:30:00+08:00",
        )
        r_n1_local = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "帮我看看本地环境之前定过几台？"},
        ).json
        self.assertEqual(r_n1_local["ask_kind"], "evolution")
        self.assertIn("2 台", r_n1_local["answer"])
        self.assertNotIn("99 台", r_n1_local["answer"])
        self.assertEqual(r_n1_local["resolved_issues"][0]["active_id"], "f-r2-qs-local-2")

        # ------------------------------------------------------------------
        # 3) B5-b: Attach《星桥配置清单.pdf.md》directly under「青杉采购评审会」(`m_qs_host`)!
        #    Test in BOTH single-project DB (`青杉` only) AND dual-project DB (`青杉` + `星桥`),
        #    across BOTH global Ask and meeting-scoped Ask on `m_qs_host`!
        # ------------------------------------------------------------------
        r_att_star_on_qs = self.client.post(
            f"/live/v2/meetings/{m_qs_host}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥生产服务器配置清单：6 台服务器。".encode("utf-8")), "星桥配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_star_on_qs.status_code, 201)

        qs_scoped_sid = self.client.post(
            f"/live/v2/meetings/{m_qs_host}/ask/session",
            headers=self.owner_h,
            json={},
        ).json["session_id"]

        # (3a) Single-project DB (`青杉` only): global & meeting-scoped `青杉配置清单 PDF 和会议定的一样吗？`
        for url_b5b, sid_b5b in (
            ("/live/v2/ask", sid),
            (f"/live/v2/meetings/{m_qs_host}/ask", qs_scoped_sid),
        ):
            r_b5b_single = self.client.post(
                url_b5b,
                headers=self.owner_h,
                json={"session_id": sid_b5b, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_b5b_single["ask_kind"], "multisource_comparison", url_b5b)
            self.assertIsNone(r_b5b_single["document_evidence"], url_b5b)
            self.assertIsNone(r_b5b_single["meeting_evidence"], url_b5b)
            self.assertEqual(r_b5b_single["meeting_resolution_status"], "no_matching_document", url_b5b)
            self.assertNotIn("星桥", json.dumps(r_b5b_single, ensure_ascii=False), url_b5b)
            self.assertNotIn("99", r_b5b_single["answer"], url_b5b)
            self.assertNotIn("99 台", json.dumps(r_b5b_single, ensure_ascii=False), url_b5b)

        # (3b) Dual-project DB (`青杉` 99 台 + `星桥` 3 台, still with《星桥配置清单.pdf.md》attached under「青杉采购评审会」):
        m_star_dec = self._create_ended_meeting(
            "星桥正式采购会",
            [("s1", "星桥生产服务器正式定为 3 台。")],
            occurred_at="2026-11-25T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_dec,
            [{
                "id": "f-r2-star-3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "r2-star-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "3 台",
                "numeric_value": 3,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-25T10:30:00+08:00",
        )
        for url_b5b, sid_b5b in (
            ("/live/v2/ask", sid),
            (f"/live/v2/meetings/{m_qs_host}/ask", qs_scoped_sid),
        ):
            r_b5b_dual = self.client.post(
                url_b5b,
                headers=self.owner_h,
                json={"session_id": sid_b5b, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_b5b_dual["ask_kind"], "multisource_comparison", url_b5b)
            self.assertIsNone(r_b5b_dual["document_evidence"], url_b5b)
            self.assertIsNone(r_b5b_dual["meeting_evidence"], url_b5b)
            self.assertEqual(r_b5b_dual["meeting_resolution_status"], "no_matching_document", url_b5b)
            self.assertNotIn("星桥", json.dumps(r_b5b_dual, ensure_ascii=False), url_b5b)
            self.assertNotIn("99", r_b5b_dual["answer"], url_b5b)
            self.assertNotIn("99 台", json.dumps(r_b5b_dual, ensure_ascii=False), url_b5b)
            self.assertNotIn("3 台", json.dumps(r_b5b_dual, ensure_ascii=False), url_b5b)

    def test_codex_astra_round3_b5r1_xia_and_multi_comma_b5r2_doc_exclusion_and_mr3_env_ssot_invariants(self):
        """Codex 6.3 Astra High Round 3 (#138) 7+ exact structural regressions:
        - B5-R1:
          (1) `请问下沙，之前定过几台？` MUST NOT swallow leading `下` via `请问下` and MUST NOT fall back to `青杉 99 台`;
          (2) `蓝海，生产环境，之前定过几台？` (multi-comma pause with intermediate environment segment) MUST extract `蓝海`
              and NEVER fall back to `青杉 99 台`!
        - B5-R2:
          (3a) `《星桥配置清单.pdf.md》` (>320 chars body ending with `本清单仅用于星桥，严禁用于青杉项目。`) attached under
               a neutral-title meeting: asking `青杉配置清单 PDF 和会议定的一样吗？` MUST return `no_matching_document`
               (`document_evidence=None`, `meeting_evidence=None`) — primary filename title entity `星桥` is never
               diluted by body mentions and exclusion statement `严禁用于青杉项目` hard-blocks `青杉`;
          (3b) Entity-free generic filename `《配置清单.pdf.md》` whose body contains `严禁用于青杉项目` (even attached directly
               to scoped meeting or queried globally) ALSO rejects `青杉` (`no_matching_document` on `青杉配置清单...`,
               and `meeting_evidence=None` on unnamed `配置清单 PDF 和会议定的一样吗？`)!
        - M-R3:
          (4–7) Sole `青杉` (`production` 99 台) DB: `灾备环境之前定过几台？` / `云端环境之前定过几台？` /
                `仿真环境之前定过几台？` / `试点环境之前定过几台？` (plus `容灾`/`公有云`/`模拟环境`/`试运行`/`沙箱环境`/`灰度环境`/`核心网`)
                MUST NEVER fall back to `production` 99 台;
          (SSOT Invariant) Direct module-level structural invariant assertion confirming every environment/scope token in
                `_V31_GENERIC_NON_ENTITY_WORDS` & `_V31_GENERIC_ASCII_NON_ENTITY_WORDS` originates from
                `_V31_ENV_CANONICAL_FAMILIES` and activates `_detect_v31_scope_aliases`!
        """
        import io
        from live import meeting_ask as ma_mod

        # ------------------------------------------------------------------
        # 0) M-R3 Structural Single-Source Invariant Assertion
        # ------------------------------------------------------------------
        all_cjk_env = frozenset().union(*(
            {t for t in toks if not t.isascii()}
            for toks in ma_mod._V31_ENV_CANONICAL_FAMILIES.values()
        ))
        # Every `...环境` generic word (except bare `"环境"` itself) and environment root in `_V31_GENERIC_NON_ENTITY_WORDS`
        # MUST be covered by `_V31_ENV_CANONICAL_FAMILIES` and produce non-empty scope aliases!
        for w in ma_mod._V31_GENERIC_NON_ENTITY_WORDS:
            if w != "环境" and (w.endswith("环境") or w in {
                "生产", "测试", "预发", "灰度", "开发", "线上", "线下", "本地", "内网", "外网",
                "灾备", "容灾", "备站", "灾备站", "云端", "云上", "公有云", "私有云",
                "仿真", "模拟", "试点", "试运行", "核心网", "沙箱",
            }):
                self.assertIn(w, all_cjk_env, f"environment word {w!r} must come from _V31_ENV_CANONICAL_FAMILIES")
                aliases = ma_mod._detect_v31_scope_aliases(f"{w}之前定过几台？")
                self.assertTrue(aliases, f"environment word {w!r} must activate _detect_v31_scope_aliases")
                if w not in ma_mod._V31_ENV_CANONICAL_FAMILIES["production"]:
                    self.assertNotIn("production", aliases, f"non-production word {w!r} must not alias to production")

        for aw in ("prod", "production", "test", "testing", "qa", "staging", "preprod", "uat", "dev", "development",
                   "local", "dr", "cloud", "sim", "simulation", "pilot", "sandbox"):
            self.assertIn(aw, ma_mod._V31_GENERIC_ASCII_NON_ENTITY_WORDS)
            self.assertTrue(ma_mod._detect_v31_scope_aliases(f"{aw}环境之前定过几台？"), aw)

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # Seed sole project `青杉` (production = 99 台)
        m_qs = self._create_ended_meeting(
            "青杉生产定案评审",
            [("s1", "青杉生产环境服务器最终正式拍板定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-r3-qs-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "r3-qs-srv-cap",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # ------------------------------------------------------------------
        # 1) B5-R1: `请问下沙，之前定过几台？` & multi-comma `蓝海，生产环境，之前定过几台？`
        # ------------------------------------------------------------------
        for b5r1_q in (
            "请问下沙，之前定过几台？",
            "我想问下沙之前定过几台？",
            "蓝海，生产环境，之前定过几台？",
            "请问下沙，生产环境，服务器，之前定过几台？",
        ):
            r_b5r1 = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": b5r1_q},
            ).json
            self.assertEqual(r_b5r1["ask_kind"], "evolution", b5r1_q)
            self.assertEqual(r_b5r1["timeline"], [], b5r1_q)
            self.assertEqual(r_b5r1["resolved_issues"], [], b5r1_q)
            self.assertNotIn("青杉", json.dumps(r_b5r1, ensure_ascii=False), b5r1_q)
            self.assertNotIn("99", r_b5r1["answer"], b5r1_q)
            self.assertNotIn("99 台", json.dumps(r_b5r1, ensure_ascii=False), b5r1_q)

        # Positive twin: multi-comma pause naming `青杉` ("青杉，生产环境，之前定过几台？") and colloquial `请问下，生产环境之前定过几台？` DO recall 99 台!
        for pos_q in ("青杉，生产环境，之前定过几台？", "请问下，生产环境之前定过几台？"):
            r_pos = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": pos_q},
            ).json
            self.assertEqual(r_pos["ask_kind"], "evolution", pos_q)
            self.assertIn("99 台", r_pos["answer"], pos_q)

        # ------------------------------------------------------------------
        # 2) M-R3: Disaster recovery / cloud / simulation / pilot environment queries NEVER fall back to `production` 99 台!
        # ------------------------------------------------------------------
        for mr3_q in (
            "灾备环境之前定过几台？",
            "云端环境之前定过几台？",
            "仿真环境之前定过几台？",
            "试点环境之前定过几台？",
            "容灾之前定过几台？",
            "公有云之前定过几台？",
            "模拟环境之前定过几台？",
            "试运行之前定过几台？",
            "沙箱环境之前定过几台？",
            "灰度环境之前定过几台？",
            "UAT环境之前定过几台？",
            "QA环境之前定过几台？",
        ):
            r_mr3 = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": mr3_q},
            ).json
            self.assertEqual(r_mr3["ask_kind"], "evolution", mr3_q)
            self.assertEqual(r_mr3["timeline"], [], mr3_q)
            self.assertNotIn("99", r_mr3["answer"], mr3_q)
            self.assertNotIn("99 台", json.dumps(r_mr3, ensure_ascii=False), mr3_q)

        # ------------------------------------------------------------------
        # 3) B5-R2 (a): `《星桥配置清单.pdf.md》` with >320-char prefix + `"本清单仅用于星桥，严禁用于青杉项目。"`
        #    attached under a neutral-title meeting -> asking `青杉配置清单 PDF 和会议定的一样吗？` MUST return `no_matching_document`!
        # ------------------------------------------------------------------
        m_neutral = self._create_ended_meeting(
            "年度附件资料归档",
            [("s1", "归档本季度收到的硬件配置附件。")],
            occurred_at="2026-11-22T10:00:00+08:00",
        )
        filler_340 = "星桥生产环境应用服务器配置明细：6 台双路机架式主机，配备冗余电源模块与双万兆光口网卡。" * 9
        self.assertGreater(len(filler_340), 340)
        star_body_with_exclusion = f"{filler_340} 附注说明：本清单仅用于星桥，严禁用于青杉项目。"
        r_att_star_excl = self.client.post(
            f"/live/v2/meetings/{m_neutral}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO(star_body_with_exclusion.encode("utf-8")), "星桥配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_star_excl.status_code, 201)

        r_b5r2_named = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_b5r2_named["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_b5r2_named["document_evidence"])
        self.assertIsNone(r_b5r2_named["meeting_evidence"])
        self.assertEqual(r_b5r2_named["meeting_resolution_status"], "no_matching_document")
        self.assertNotIn("星桥", json.dumps(r_b5r2_named, ensure_ascii=False))
        self.assertNotIn("99", r_b5r2_named["answer"])
        self.assertNotIn("6 台", r_b5r2_named["answer"])

        # ------------------------------------------------------------------
        # 4) B5-R2 (b): Entity-free generic filename `《配置清单.pdf.md》` whose body (>320 chars) contains
        #    `"严禁用于青杉项目"` MUST ALSO reject `青杉` (both globally and in meeting-scoped Ask)!
        # ------------------------------------------------------------------
        m_generic_excl = self._create_ended_meeting(
            "通用模板核对会",
            [("s1", "核对外部发来的通用硬件配置单。")],
            occurred_at="2026-11-23T10:00:00+08:00",
        )
        generic_filler_340 = "生产环境标准机架式计算节点 6 台，含双电源与本地固态阵列缓存模块。" * 11
        self.assertGreater(len(generic_filler_340), 340)
        generic_body_with_exclusion = f"{generic_filler_340} 适用边界声明：本配置单严禁用于青杉项目。"
        r_att_gen_excl = self.client.post(
            f"/live/v2/meetings/{m_generic_excl}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO(generic_body_with_exclusion.encode("utf-8")), "配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_gen_excl.status_code, 201)

        gen_scoped_sid = self.client.post(
            f"/live/v2/meetings/{m_generic_excl}/ask/session",
            headers=self.owner_h,
            json={},
        ).json["session_id"]

        for url_gen, sid_gen in (
            ("/live/v2/ask", sid),
            (f"/live/v2/meetings/{m_generic_excl}/ask", gen_scoped_sid),
        ):
            r_b5r2_gen = self.client.post(
                url_gen,
                headers=self.owner_h,
                json={"session_id": sid_gen, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_b5r2_gen["ask_kind"], "multisource_comparison", url_gen)
            self.assertIsNone(r_b5r2_gen["document_evidence"], url_gen)
            self.assertIsNone(r_b5r2_gen["meeting_evidence"], url_gen)
            self.assertEqual(r_b5r2_gen["meeting_resolution_status"], "no_matching_document", url_gen)
            self.assertNotIn("99", r_b5r2_gen["answer"], url_gen)

        # Even asking entity-free `这份配置清单 PDF 和会议定的一样吗？` inside `m_generic_excl` MUST NOT pair an excluded-青杉 doc with 青杉 99 台!
        r_b5r2_gen_unnamed_q = self.client.post(
            f"/live/v2/meetings/{m_generic_excl}/ask",
            headers=self.owner_h,
            json={"session_id": gen_scoped_sid, "question": "这份配置清单 PDF 和会议定的一样吗？"},
        ).json
        self.assertEqual(r_b5r2_gen_unnamed_q["ask_kind"], "multisource_comparison")
        self.assertIsNone(r_b5r2_gen_unnamed_q["meeting_evidence"])
        self.assertNotIn("99", r_b5r2_gen_unnamed_q["answer"])

    def test_codex_astra_round4_final_five_closures_doc_body_owner_multichunk_excl_hard_env_split_and_qingwenxia(self):
        """Codex 6.3 Astra High Round 4 (#143) 5 exact final closures:
        1) [Blocker 1] Generic filename `《配置清单.pdf.md》` WITHOUT exclusion clause whose body states
           `星桥项目生产环境服务器配置为 6 台。`: asking `青杉配置清单 PDF 和会议定的一样吗？` (both globally and in-meeting)
           MUST preserve `owner_ents={"星桥"}` and return `no_matching_document` (never wiped by empty `excluded_ents`!);
        2) [Blocker 2] Multi-chunk (3 chunks: ~897 / ~890 / ~227 chars) generic `《配置清单.pdf.md》` where ONLY chunk 3
           contains `严禁用于青杉项目。`: whole-document `(meeting_id, doc_id)` aggregation MUST reject all chunks and return
           `no_matching_document` in BOTH in-meeting and global Ask;
        3) [Major 1] Named-project explicit environment conflict hard exclusion: with sole `青杉` `production` 99 台,
           asking `青杉灾备环境之前定过几台？` / `青杉云端环境...` / `青杉仿真环境...` / `青杉试点环境...` / `青杉准生产环境...`
           MUST ALL hard-exclude `production` before scoring (0 false recall of 99 台);
        4) [Major 2] Fine-grained split of `offline` vs `local` AND `private_cloud` vs `public_cloud` vs `cloud`
           (zero cross-talk + exact self-recall + M-R3 SSOT invariant preserved);
        5) [Minor 1] Colloquial `请问下生产环境之前定过几台？` strips `请问下` before known environment/generic token
           and recalls `99 台`, while `请问下沙，之前定过几台？` preserves `下沙` with 0 false recall!
        """
        import io
        from live import meeting_ask as ma_mod

        # Verify Major 2 family independence at SSOT registry level first
        self.assertEqual(ma_mod._detect_v31_scope_families("本地环境"), {"local"})
        self.assertEqual(ma_mod._detect_v31_scope_families("线下环境"), {"offline"})
        self.assertEqual(ma_mod._detect_v31_scope_families("公有云环境"), {"public_cloud"})
        self.assertEqual(ma_mod._detect_v31_scope_families("私有云环境"), {"private_cloud"})
        self.assertEqual(ma_mod._detect_v31_scope_families("云端环境"), {"cloud"})

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # Seed sole project `青杉` (`production` = 99 台)
        m_qs = self._create_ended_meeting(
            "青杉生产定案会",
            [("s1", "青杉生产环境服务器最终正式拍板定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-r4-qs-prod-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "r4-qs-srv",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # ------------------------------------------------------------------
        # (5) Minor 1: `请问下生产环境之前定过几台？` recalls 99 台, while `请问下沙，之前定过几台？` stays 0 false recall!
        # ------------------------------------------------------------------
        for q_ok in (
            "请问下生产环境之前定过几台？",
            "查下生产环境之前定过几台？",
            "看下之前服务器定过几台？",
        ):
            r_qwx_ok = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": q_ok},
            ).json
            self.assertEqual(r_qwx_ok["ask_kind"], "evolution", q_ok)
            self.assertIn("99 台", r_qwx_ok["answer"], q_ok)

        for q_xiasha in ("请问下沙，之前定过几台？", "请问下沙之前定过几台？"):
            r_qwx_xs = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": q_xiasha},
            ).json
            self.assertEqual(r_qwx_xs["ask_kind"], "evolution", q_xiasha)
            self.assertEqual(r_qwx_xs["timeline"], [], q_xiasha)
            self.assertNotIn("99", r_qwx_xs["answer"], q_xiasha)

        # ------------------------------------------------------------------
        # (3) Major 1: Named-project explicit environment conflict hard exclusion (`青杉 + 灾备/云端/仿真/试点/准生产环境`)
        # ------------------------------------------------------------------
        for q_hard_env in (
            "青杉灾备环境之前定过几台？",
            "青杉云端环境之前定过几台？",
            "青杉仿真环境之前定过几台？",
            "青杉试点环境之前定过几台？",
            "青杉准生产环境之前定过几台？",
        ):
            r_hard_env = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": q_hard_env},
            ).json
            self.assertEqual(r_hard_env["ask_kind"], "evolution", q_hard_env)
            self.assertEqual(r_hard_env["timeline"], [], q_hard_env)
            self.assertEqual(r_hard_env["resolved_issues"], [], q_hard_env)
            self.assertNotIn("99", r_hard_env["answer"], q_hard_env)
            self.assertNotIn("99 台", json.dumps(r_hard_env, ensure_ascii=False), q_hard_env)

        # ------------------------------------------------------------------
        # (1) Blocker 1: Generic filename `《配置清单.pdf.md》` with NO exclusion clause, body = `星桥项目生产环境服务器配置为 6 台。`
        #     Both in-meeting (`m_b1_host`) and global Ask for `青杉配置清单 PDF 和会议定的一样吗？` MUST return `no_matching_document`!
        # ------------------------------------------------------------------
        m_b1_host = self._create_ended_meeting(
            "清单文件核对会",
            [("s1", "核对收到的通用命名服务器清单。")],
            occurred_at="2026-11-21T10:00:00+08:00",
        )
        r_att_b1 = self.client.post(
            f"/live/v2/meetings/{m_b1_host}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥项目生产环境服务器配置为 6 台。".encode("utf-8")), "配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_b1.status_code, 201)
        b1_scoped_sid = self.client.post(
            f"/live/v2/meetings/{m_b1_host}/ask/session",
            headers=self.owner_h,
            json={},
        ).json["session_id"]

        for url_b1, sid_b1 in (
            (f"/live/v2/meetings/{m_b1_host}/ask", b1_scoped_sid),
            ("/live/v2/ask", sid),
        ):
            r_b1 = self.client.post(
                url_b1,
                headers=self.owner_h,
                json={"session_id": sid_b1, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_b1["ask_kind"], "multisource_comparison", url_b1)
            self.assertIsNone(r_b1["document_evidence"], url_b1)
            self.assertIsNone(r_b1["meeting_evidence"], url_b1)
            self.assertEqual(r_b1["meeting_resolution_status"], "no_matching_document", url_b1)
            self.assertNotIn("99", r_b1["answer"], url_b1)
            self.assertNotIn("6 台", r_b1["answer"], url_b1)

        # ------------------------------------------------------------------
        # (2) Blocker 2: 3-chunk generic `《配置清单.pdf.md》` (~897 / ~890 / ~227 chars) where ONLY chunk 3 has `严禁用于青杉项目。`
        #     Both in-meeting (`m_b2_chunks`) and global Ask for `青杉配置清单 PDF 和会议定的一样吗？` MUST return `no_matching_document`!
        # ------------------------------------------------------------------
        m_b2_chunks = self._create_ended_meeting(
            "多页通用配置评审",
            [("s1", "核对多页分块通用配置材料。")],
            occurred_at="2026-11-22T10:00:00+08:00",
        )
        para_1 = ("标准生产环境双路机架式应用服务器配置为 6 台，配备双万兆光口模块与冗余热插拔电源单元。" * 21) + "\n\n"
        para_2 = ("存储与网络接入层采用双上联万兆交换架构，单节点本地固态阵列容量不低于四太字节并开启巡检。" * 20) + "\n\n"
        para_3 = "附则与适用范围边界说明（第三章）：本套通用硬件基准参数供外部新建节点参考，严禁用于青杉项目。"
        multi_chunk_body = para_1 + para_2 + para_3
        r_att_b2 = self.client.post(
            f"/live/v2/meetings/{m_b2_chunks}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO(multi_chunk_body.encode("utf-8")), "配置清单.pdf.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_b2.status_code, 201)
        b2_doc_id = r_att_b2.json["doc_id"]
        self.assertGreaterEqual(r_att_b2.json["chunk_count"], 3)
        with self.store.read_transaction(fenced=True) as db:
            b2_passages = db.execute(
                "SELECT ordinal, length(text), text FROM wb_local_passage WHERE meeting_id=? AND doc_id=? ORDER BY ordinal ASC",
                (m_b2_chunks, b2_doc_id),
            ).fetchall()
        self.assertGreaterEqual(len(b2_passages), 3)
        self.assertNotIn("青杉", b2_passages[0][2])
        self.assertNotIn("青杉", b2_passages[1][2])
        self.assertIn("严禁用于青杉项目", b2_passages[-1][2])

        b2_scoped_sid = self.client.post(
            f"/live/v2/meetings/{m_b2_chunks}/ask/session",
            headers=self.owner_h,
            json={},
        ).json["session_id"]
        for url_b2, sid_b2 in (
            (f"/live/v2/meetings/{m_b2_chunks}/ask", b2_scoped_sid),
            ("/live/v2/ask", sid),
        ):
            r_b2 = self.client.post(
                url_b2,
                headers=self.owner_h,
                json={"session_id": sid_b2, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_b2["ask_kind"], "multisource_comparison", url_b2)
            self.assertIsNone(r_b2["document_evidence"], url_b2)
            self.assertIsNone(r_b2["meeting_evidence"], url_b2)
            self.assertEqual(r_b2["meeting_resolution_status"], "no_matching_document", url_b2)
            self.assertNotIn("99", r_b2["answer"], url_b2)
            self.assertNotIn("6 台", r_b2["answer"], url_b2)

        # ------------------------------------------------------------------
        # (4) Major 2: `offline` vs `local` AND `private_cloud` vs `public_cloud` strict isolation + exact self-recall!
        # ------------------------------------------------------------------
        # First seed ONLY `local` (3 台) and `public_cloud` (12 台) for `青杉`:
        # asking `线下环境` (`offline`) MUST NOT match `local` (3 台), and asking `私有云` (`private_cloud`) MUST NOT match `public_cloud` (12 台)!
        m_qs_loc_pub = self._create_ended_meeting(
            "青杉本地与公有云定案",
            [("s1", "青杉本地环境定为 3 台，青杉公有云环境定为 12 台。")],
            occurred_at="2026-11-24T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_loc_pub,
            [
                {
                    "id": "f-r4-qs-local-3",
                    "modality": "confirmed",
                    "kind": "decision",
                    "initiative": "青杉",
                    "subject": "青杉服务器",
                    "issue_id": "r4-qs-srv",
                    "aspect_key": "equipment_quantity",
                    "scope": "local",
                    "value": "3 台",
                    "numeric_value": 3,
                    "unit": "台",
                    "evidence_ids": [1],
                },
                {
                    "id": "f-r4-qs-pubcloud-12",
                    "modality": "confirmed",
                    "kind": "decision",
                    "initiative": "青杉",
                    "subject": "青杉服务器",
                    "issue_id": "r4-qs-srv",
                    "aspect_key": "equipment_quantity",
                    "scope": "public_cloud",
                    "value": "12 台",
                    "numeric_value": 12,
                    "unit": "台",
                    "evidence_ids": [1],
                },
            ],
            recipient_id=self.rid,
            known_at="2026-11-24T10:30:00+08:00",
        )

        for miss_split_q in (
            "线下环境之前定过几台？",
            "青杉线下环境之前定过几台？",
            "私有云之前定过几台？",
            "青杉私有云环境之前定过几台？",
        ):
            r_miss_sp = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": miss_split_q},
            ).json
            self.assertEqual(r_miss_sp["ask_kind"], "evolution", miss_split_q)
            self.assertEqual(r_miss_sp["timeline"], [], miss_split_q)
            self.assertNotIn("3 台", r_miss_sp["answer"], miss_split_q)
            self.assertNotIn("12 台", r_miss_sp["answer"], miss_split_q)
            self.assertNotIn("99 台", r_miss_sp["answer"], miss_split_q)

        # Now seed `offline` (5 台) and `private_cloud` (8 台) and verify all 4 fine-grained scopes recall their exact own values without cross-talk!
        m_qs_off_priv = self._create_ended_meeting(
            "青杉线下与私有云定案",
            [("s1", "青杉线下环境定为 5 台，青杉私有云环境定为 8 台。")],
            occurred_at="2026-11-25T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs_off_priv,
            [
                {
                    "id": "f-r4-qs-offline-5",
                    "modality": "confirmed",
                    "kind": "decision",
                    "initiative": "青杉",
                    "subject": "青杉服务器",
                    "issue_id": "r4-qs-srv",
                    "aspect_key": "equipment_quantity",
                    "scope": "offline",
                    "value": "5 台",
                    "numeric_value": 5,
                    "unit": "台",
                    "evidence_ids": [1],
                },
                {
                    "id": "f-r4-qs-privcloud-8",
                    "modality": "confirmed",
                    "kind": "decision",
                    "initiative": "青杉",
                    "subject": "青杉服务器",
                    "issue_id": "r4-qs-srv",
                    "aspect_key": "equipment_quantity",
                    "scope": "private_cloud",
                    "value": "8 台",
                    "numeric_value": 8,
                    "unit": "台",
                    "evidence_ids": [1],
                },
            ],
            recipient_id=self.rid,
            known_at="2026-11-25T10:30:00+08:00",
        )

        for exact_q, expected_val, expected_fid, forbidden_vals in (
            ("青杉本地环境之前定过几台？", "3 台", "f-r4-qs-local-3", ("5 台", "8 台", "12 台", "99 台")),
            ("青杉线下环境之前定过几台？", "5 台", "f-r4-qs-offline-5", ("3 台", "8 台", "12 台", "99 台")),
            ("青杉公有云环境之前定过几台？", "12 台", "f-r4-qs-pubcloud-12", ("3 台", "5 台", "8 台", "99 台")),
            ("青杉私有云环境之前定过几台？", "8 台", "f-r4-qs-privcloud-8", ("3 台", "5 台", "12 台", "99 台")),
        ):
            r_exact_sp = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": exact_q},
            ).json
            self.assertEqual(r_exact_sp["ask_kind"], "evolution", exact_q)
            self.assertEqual([ri["active_id"] for ri in r_exact_sp["resolved_issues"]], [expected_fid], exact_q)
            self.assertIn(expected_val, r_exact_sp["answer"], exact_q)
            for fb_v in forbidden_vals:
                self.assertNotIn(fb_v, r_exact_sp["answer"], exact_q)

    def test_codex_astra_round5_mixed_project_chunk_ownership_and_ascii_env_phrase_ssot_invariants(self):
        """Codex 6.3 Astra High Round 5 (#146) final 2 regressions:
        1) [Blocker R5-1] Multi-project generic `《配置清单.pdf.md》` with Chunk 1 = `星桥 6 台` and Chunk 2 = `青杉 99 台`
           (both projects having active meeting decisions) MUST check chunk-level own ownership `chunk_owner_ents`:
           - Order A (Chunk 1 `星桥 6 台` + Chunk 2 `青杉 99 台`): asking `青杉配置清单 PDF 和会议定的一样吗？` MUST cite Chunk 2 (`青杉 99 台`) vs `青杉` meeting decision (NEVER Chunk 1 `星桥 6 台`)!
           - Order B (swapped: Chunk 1 `青杉 99 台` + Chunk 2 `星桥 6 台`): asking `星桥配置清单 PDF 和会议定的一样吗？` MUST cite Chunk 2 (`星桥 6 台`) vs `星桥` meeting decision (NEVER Chunk 1 `青杉 99 台`)!
        2) [Major R5-2] Complete ASCII environment phrase SSOT (`_` / `-` / space) without splitting bare words (`private`/`public`/`dedicated`/`gov`/`hybrid`/`core`/`dr_site` -> `site`) into `_V31_GENERIC_ASCII_NON_ENTITY_WORDS`:
           - ASCII SSOT invariant: EVERY env-derived token in `_V31_ENV_ASCII_WORDS` (`_V31_GENERIC_ASCII_NON_ENTITY_WORDS - _V31_BASE_NON_ENV_ASCII_WORDS`) MUST activate `_detect_v31_scope_aliases`, and bare words `private`/`public`/`dedicated`/`gov`/`hybrid`/`core`/`site` MUST NOT be in `_V31_GENERIC_ASCII_NON_ENTITY_WORDS`!
           - With sole `青杉` `production` 99 台: `private-cloud` / `public-cloud` / `private cloud` / `public cloud` / `Private 项目` / `Public 项目` ALL produce 0 false recall of `青杉` `production` 99 台!
        """
        import io
        from live import meeting_ask as ma_mod

        # ------------------------------------------------------------------
        # 0) R5-2 ASCII SSOT Invariant Assertion
        # ------------------------------------------------------------------
        for forbidden_bare in ("private", "public", "dedicated", "gov", "hybrid", "core", "site"):
            self.assertNotIn(
                forbidden_bare,
                ma_mod._V31_GENERIC_ASCII_NON_ENTITY_WORDS,
                f"bare word {forbidden_bare!r} must NOT be split into _V31_GENERIC_ASCII_NON_ENTITY_WORDS",
            )
        env_derived_ascii = ma_mod._V31_GENERIC_ASCII_NON_ENTITY_WORDS - ma_mod._V31_BASE_NON_ENV_ASCII_WORDS
        self.assertEqual(env_derived_ascii, ma_mod._V31_ENV_ASCII_WORDS)
        for asc_tok in ma_mod._V31_ENV_ASCII_WORDS:
            aliases = ma_mod._detect_v31_scope_aliases(f"{asc_tok} 之前定过几台？")
            self.assertTrue(aliases, f"env-derived ASCII token {asc_tok!r} must activate _detect_v31_scope_aliases")

        self._enable_cross_meeting_assist()
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "learn_future": True,
                "allow_history_questions": True,
                "cross_meeting_assist": True,
            },
        )
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # Seed sole project `青杉` (`production` = 99 台) first to test R5-2 single-project fallback isolation!
        m_qs = self._create_ended_meeting(
            "青杉生产定案评审",
            [("s1", "青杉生产环境服务器最终定为 99 台。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-r5-qs-99",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青杉",
                "subject": "青杉服务器",
                "issue_id": "r5-qs-srv",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "99 台",
                "numeric_value": 99,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T10:30:00+08:00",
        )

        # ------------------------------------------------------------------
        # 1) R5-2: `private-cloud` / `public-cloud` / `private cloud` / `public cloud` / `Private 项目` / `Public 项目`
        #    MUST ALL produce 0 false recall of `青杉` `production` 99 台!
        # ------------------------------------------------------------------
        for r52_q in (
            "private-cloud之前定过几台？",
            "public-cloud之前定过几台？",
            "private cloud之前定过几台？",
            "public cloud之前定过几台？",
            "青杉 private-cloud 之前定过几台？",
            "青杉 public-cloud 之前定过几台？",
            "Private 项目之前定过几台？",
            "Public 项目之前定过几台？",
            "Core 项目之前定过几台？",
        ):
            r_r52 = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": r52_q},
            ).json
            self.assertEqual(r_r52["ask_kind"], "evolution", r52_q)
            self.assertEqual(r_r52["timeline"], [], r52_q)
            self.assertEqual(r_r52["resolved_issues"], [], r52_q)
            self.assertNotIn("99", r_r52["answer"], r52_q)
            self.assertNotIn("99 台", json.dumps(r_r52, ensure_ascii=False), r52_q)

        # ------------------------------------------------------------------
        # 2) R5-1: Bidirectional multi-project generic `《配置清单.pdf.md》` chunk ownership verification!
        #    Seed `星桥` (`production` = 6 台) alongside `青杉` (`production` = 99 台).
        # ------------------------------------------------------------------
        m_star = self._create_ended_meeting(
            "星桥生产定案评审",
            [("s1", "星桥生产环境服务器最终定为 6 台。")],
            occurred_at="2026-11-21T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star,
            [{
                "id": "f-r5-star-6",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "issue_id": "r5-star-srv",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "6 台",
                "numeric_value": 6,
                "unit": "台",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-21T10:30:00+08:00",
        )

        # Test BOTH boundary-packed chunks (~810 chars each) AND strictly disjoint chunks (>950 chars each)!
        for suffix_lbl, mult in (("packed", 18), ("disjoint", 23)):
            star_chunk_text = "第一章：星桥项目生产环境应用服务器配置为 6 台，采用双路机架式主机与双万兆冗余网卡模块。" * mult
            qs_chunk_text = "第二章：青杉项目生产环境应用服务器配置为 99 台，采用高密度计算节点与双电源热插拔模块。" * mult

            # Order A: Chunk 1 = `星桥 6 台`, Chunk 2 = `青杉 99 台` -> asking `青杉配置清单 PDF 和会议定的一样吗？` MUST pick `青杉 99 台`!
            m_mix_order_a = self._create_ended_meeting(
                f"多项目合册清单核对A_{suffix_lbl}",
                [("s1", "核对星桥在前、青杉在后的合册配置清单。")],
                occurred_at="2026-11-22T10:00:00+08:00",
            )
            r_att_mix_a = self.client.post(
                f"/live/v2/meetings/{m_mix_order_a}/references",
                headers=self.owner_h,
                data={"file": (io.BytesIO(f"{star_chunk_text}\n\n{qs_chunk_text}".encode("utf-8")), "配置清单.pdf.md")},
                content_type="multipart/form-data",
            )
            self.assertEqual(r_att_mix_a.status_code, 201)
            self.assertGreaterEqual(r_att_mix_a.json["chunk_count"], 2)

            sid_mix_a = self.client.post(
                f"/live/v2/meetings/{m_mix_order_a}/ask/session",
                headers=self.owner_h,
                json={},
            ).json["session_id"]
            r_mix_a_qs = self.client.post(
                f"/live/v2/meetings/{m_mix_order_a}/ask",
                headers=self.owner_h,
                json={"session_id": sid_mix_a, "question": "青杉配置清单 PDF 和会议定的一样吗？"},
            ).json
            self.assertEqual(r_mix_a_qs["ask_kind"], "multisource_comparison", suffix_lbl)
            self.assertIsNotNone(r_mix_a_qs["document_evidence"], suffix_lbl)
            self.assertIn("青杉", r_mix_a_qs["document_evidence"]["quote"], suffix_lbl)
            self.assertIn("99 台", r_mix_a_qs["document_evidence"]["quote"], suffix_lbl)
            self.assertNotIn("星桥", r_mix_a_qs["document_evidence"]["quote"], suffix_lbl)
            self.assertNotIn("6 台", r_mix_a_qs["document_evidence"]["quote"], suffix_lbl)
            self.assertEqual(r_mix_a_qs["meeting_evidence"]["fact_id"], "f-r5-qs-99", suffix_lbl)

            # Order B (swapped): Chunk 1 = `青杉 99 台`, Chunk 2 = `星桥 6 台` -> asking `星桥配置清单 PDF 和会议定的一样吗？` MUST pick `星桥 6 台`!
            m_mix_order_b = self._create_ended_meeting(
                f"多项目合册清单核对B_{suffix_lbl}",
                [("s1", "核对青杉在前、星桥在后的合册配置清单。")],
                occurred_at="2026-11-23T10:00:00+08:00",
            )
            r_att_mix_b = self.client.post(
                f"/live/v2/meetings/{m_mix_order_b}/references",
                headers=self.owner_h,
                data={"file": (io.BytesIO(f"{qs_chunk_text}\n\n{star_chunk_text}".encode("utf-8")), "配置清单.pdf.md")},
                content_type="multipart/form-data",
            )
            self.assertEqual(r_att_mix_b.status_code, 201)
            self.assertGreaterEqual(r_att_mix_b.json["chunk_count"], 2)

            sid_mix_b = self.client.post(
                f"/live/v2/meetings/{m_mix_order_b}/ask/session",
                headers=self.owner_h,
                json={},
            ).json["session_id"]
            for url_b, s_b in ((f"/live/v2/meetings/{m_mix_order_b}/ask", sid_mix_b), ("/live/v2/ask", sid)):
                r_mix_b_star = self.client.post(
                    url_b,
                    headers=self.owner_h,
                    json={"session_id": s_b, "question": "星桥配置清单 PDF 和会议定的一样吗？"},
                ).json
                self.assertEqual(r_mix_b_star["ask_kind"], "multisource_comparison", f"{suffix_lbl}:{url_b}")
                self.assertIsNotNone(r_mix_b_star["document_evidence"], f"{suffix_lbl}:{url_b}")
                self.assertIn("星桥", r_mix_b_star["document_evidence"]["quote"], f"{suffix_lbl}:{url_b}")
                self.assertIn("6 台", r_mix_b_star["document_evidence"]["quote"], f"{suffix_lbl}:{url_b}")
                self.assertNotIn("青杉", r_mix_b_star["document_evidence"]["quote"], f"{suffix_lbl}:{url_b}")
                self.assertNotIn("99 台", r_mix_b_star["document_evidence"]["quote"], f"{suffix_lbl}:{url_b}")
                self.assertEqual(r_mix_b_star["meeting_evidence"]["fact_id"], "f-r5-star-6", f"{suffix_lbl}:{url_b}")


if __name__ == "__main__":
    unittest.main()

