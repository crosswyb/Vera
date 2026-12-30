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


if __name__ == "__main__":
    unittest.main()

