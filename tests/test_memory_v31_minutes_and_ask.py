"""V3.1 Phase C minutes private delta isolation (M14/M22), sync-memory-correction, and Ask Vera F6/R4-B1/R4-B2/R4-M2 tests."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from live.minutes_service import render as render_minutes, strip_private_continuity
from live.workbench_contracts import MeetingPermissions, NewMeeting, NewQuestion, Utterance
from live_api import create_app


class _FakeFeishuCLI:
    def status(self, use_cache=True):
        return {
            "available": True,
            "connected": True,
            "account_name": "合成测试账号",
            "account_key": "acct-synthetic-1",
            "configured": True,
            "message": "ok",
            "version": "1.0.0",
        }

    def validate_folder(self, folder):
        return {"ok": True, "token": "fldcnSynthetic123", "name": "合成归档目录"}

    def search_chats(self, query):
        return [{"chat_id": "oc_synthetic_group_1", "name": "合成项目交付群"}]


class MemoryV31MinutesAndAskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-v31-min-ask-")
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
                    "api_key": "sk-synthetic-v31-ask-secret",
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
                "WORKBENCH_FEISHU_CLIENT": _FakeFeishuCLI(),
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
        if (fw := self.app.extensions.get("feishu_worker")) and fw.thread.is_alive():
            self.addCleanup(fw.close)

        seed = self.store.seed(fixture=True)
        self.project_id = seed["project_id"]
        self.owner = seed["members"][0]
        self.owner_h = {
            "Authorization": f"Bearer {self.owner['token']}",
            "Origin": "http://localhost",
        }
        self.client = self.app.test_client()
        self.recipient = self.ask.current_recipient()
        self.rid = self.recipient["recipient_id"]

    def _enable_assist(self, *, allow_history_default=True):
        resp = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "artifact_contract": 1,
                "learn_future": True,
                "allow_history_questions": allow_history_default,
                "cross_meeting_assist": True,
            },
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json

    def _create_ended_meeting(self, title: str, segments: list[tuple[str, str]], *, occurred_at: str):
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

    # ------------------------------------------------------------------
    # 1. Minutes Private Delta Isolation, Outbound Strip & Feishu/Obsidian Fence
    # ------------------------------------------------------------------
    def test_minutes_private_delta_outbound_strip_feishu_block_and_sync_correction(self):
        self._enable_assist()
        m_prev = self._create_ended_meeting(
            "星桥生产配置定案会",
            [("s1", "因为压测未过，星桥生产环境最终改为 3 台服务器，保留扩容位。")],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_prev,
            [{
                "id": "fact-star-nov25",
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
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-25T15:00:00+08:00",
        )

        # Meeting 2: discussion-only ("未正式变更") + progress ("暂未找到部署完成和复测通过记录")
        m_disc = self._create_ended_meeting(
            "星桥交付周同步",
            [
                ("s1", "有人提议星桥生产环境要不调回 2 台服务器控制首期成本，会上未作正式变更。"),
                ("s2", "目前三台设备已到货，计划下周二安排进场部署。"),
            ],
            occurred_at="2026-12-20T14:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_disc,
            [
                {
                    "id": "fact-star-disc-2",
                    "modality": "proposed",
                    "kind": "decision",
                    "initiative": "星桥",
                    "subject": "星桥服务器",
                    "aspect_key": "server_count",
                    "scope": "生产环境",
                    "value": "调回 2 台服务器",
                    "numeric_value": 2,
                    "unit": "count",
                    "evidence_ids": [1],
                },
                {
                    "id": "fact-star-prog-1",
                    "modality": "progress",
                    "kind": "action_item",
                    "initiative": "星桥",
                    "subject": "星桥部署进度",
                    "aspect_key": "deploy_progress",
                    "scope": "生产环境",
                    "value": "三台设备已到货，计划下周二进场部署",
                    "evidence_ids": [2],
                },
            ],
            recipient_id=self.rid,
            known_at="2026-12-20T15:00:00+08:00",
        )

        cont = self.client.get(f"/live/v2/meetings/{m_disc}/continuity", headers=self.owner_h).json
        self.assertGreaterEqual(len(cont["private_delta"]), 2)
        server_delta = next(d for d in cont["private_delta"] if "服务器" in d["subject"])
        self.assertEqual(server_delta["badge"], "未正式变更")
        self.assertIn("3 台服务器", server_delta["previous"])
        prog_delta = next(d for d in cont["private_delta"] if "部署进度" in d["subject"])
        self.assertIn("暂未找到部署完成和复测通过记录", prog_delta["unconfirmed"])

        # Backfilled old recording from Nov 1 ingested today -> marked as "补录", never overrides Nov 25 decision!
        m_backfill = self._create_ended_meeting(
            "星桥早期估算补录",
            [("s1", "最初按 2 台服务器做预算初估。")],
            occurred_at="2026-11-01T09:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_backfill,
            [{
                "id": "fact-star-nov01-bf",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "2 台服务器初估",
                "numeric_value": 2,
                "unit": "count",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-30T11:00:00+08:00",
        )
        bf_cont = self.client.get(f"/live/v2/meetings/{m_backfill}/continuity", headers=self.owner_h).json
        bf_delta = next(d for d in bf_cont["private_delta"] if "服务器" in d["subject"])
        self.assertEqual(bf_delta["badge"], "补录")
        self.assertTrue(bf_delta["is_backfill"])

        # Outbound isolation (M14/M22): minutes endpoint, summary file, and render() carry ZERO private_delta
        r_min = self.client.get(f"/live/v2/meetings/{m_disc}/minutes?section=focus", headers=self.owner_h)
        self.assertEqual(r_min.status_code, 200)
        for forbidden_key in ("private_delta", "private_continuity_delta", "pre_meeting_summary", "active_reminders"):
            self.assertNotIn(forbidden_key, r_min.json)
        self.assertNotIn("11-25", json.dumps(r_min.json, ensure_ascii=False))

        dirty_proj = {
            "title": "星桥交付周同步",
            "revision": 1,
            "sections": {"focus": [], "metrics": [], "decisions": [], "actions": [], "questions": []},
            "private_delta": cont["private_delta"],
            "pre_meeting_summary": cont["pre_meeting_summary"],
        }
        cleaned_proj = strip_private_continuity(dirty_proj)
        self.assertNotIn("private_delta", cleaned_proj)
        md_out = render_minutes(dirty_proj)
        self.assertNotIn("与上次相比", md_out)
        self.assertNotIn("3 台服务器", md_out)

        # Minutes sync-memory-correction: whitespace/formatting or different scope ("测试环境") -> substantive_change=False
        r_fmt = self.client.post(
            f"/live/v2/meetings/{m_disc}/minutes/sync-memory-correction",
            headers=self.owner_h,
            json={
                "scope": "生产环境",
                "baseline_text": "- 生产环境：维持 3 台服务器，保留扩容位\n- 测试环境：1 台服务器",
                "edited_text": "## 会议结论\n* 生产环境：维持 3 台服务器，保留扩容位。\n* 测试环境：改为 2 台服务器联调",
            },
        )
        self.assertEqual(r_fmt.status_code, 200)
        self.assertFalse(r_fmt.json["substantive_change"])
        self.assertFalse(r_fmt.json["synced"])

        # Substantive production scope edit -> dry_run preview then commit appends new corrected version while keeping Nov 25 immutable!
        r_dry = self.client.post(
            f"/live/v2/meetings/{m_disc}/minutes/sync-memory-correction",
            headers=self.owner_h,
            json={
                "scope": "生产环境",
                "baseline_text": "- 生产环境：维持 3 台服务器，保留扩容位",
                "edited_text": "- 生产环境：经管理层确认改为 4 台服务器，保留扩容位",
                "dry_run": True,
            },
        )
        self.assertEqual(r_dry.status_code, 200)
        self.assertTrue(r_dry.json["substantive_change"])
        self.assertFalse(r_dry.json["synced"])

        r_sync = self.client.post(
            f"/live/v2/meetings/{m_disc}/minutes/sync-memory-correction",
            headers=self.owner_h,
            json={
                "scope": "生产环境",
                "baseline_text": "- 生产环境：维持 3 台服务器，保留扩容位",
                "edited_text": "- 生产环境：经管理层确认改为 4 台服务器，保留扩容位",
                "dry_run": False,
            },
        )
        self.assertEqual(r_sync.status_code, 200)
        self.assertTrue(r_sync.json["synced"])
        with self.store.read_transaction() as db:
            orig_fact = self.wb.business_memory._read(db, "wb_memory_fact", f"{self.project_id}:fact-star-nov25")
            self.assertEqual(orig_fact["value"], "3 台服务器")
            orig_seg = self.wb.business_memory._resolve_meeting_segment_in(db, m_prev, "s1")
            self.assertIn("3 台服务器", orig_seg["text"])
        settled = self.wb.business_memory.resolve_issue_state(self.owner, "星桥", "server_count", "生产环境")
        self.assertEqual(settled["active"]["id"], r_sync.json["fact_id"])
        self.assertTrue(settled["active"]["curated"])

        # Feishu outbound fence: preview/confirm blocked with 409 when target meeting is local_only!
        m_f = self.wb.create(
            self.owner,
            NewMeeting(title="星桥外发围栏验证会", permissions=MeetingPermissions(model=True, model_recipient=self.rid)),
            require_recipient=True,
        )["id"]
        q = self.wb.question(self.owner, m_f, NewQuestion(title="机柜进场检查要求"))
        self.wb.utterance(self.owner, m_f, Utterance(segment_id="s1", text="敏感内部成本底价仅本机记录。"), interactive=True)
        self.wb.control(self.owner, m_f, "end")
        with self.store.transaction() as db:
            self.store._put(db, "wb_feishu_job", "fjob-local-test", {
                "id": "fjob-local-test",
                "project_id": self.project_id,
                "meeting_id": m_f,
                "question_id": q["id"],
                "title": "外发测试",
                "state": "awaiting",
                "stage": "doc",
                "created_at": 100.0,
            })
            m_row = self.store._get(db, "wb_meeting", m_f)
            m_row["local_only"] = {"active": True, "state": "local_only", "restricted_segment_ids": ["s1"]}
            self.store._put(db, "wb_meeting", m_f, m_row)

        r_feishu_prev = self.client.post("/live/v2/feishu/jobs/fjob-local-test/preview", headers=self.owner_h, json={})
        self.assertEqual(r_feishu_prev.status_code, 409)
        self.assertIn("仅本机", r_feishu_prev.json["error"])

        r_feishu_conf = self.client.post(
            "/live/v2/feishu/jobs/fjob-local-test/confirm",
            headers=self.owner_h,
            json={"fingerprint": "a" * 64},
        )
        self.assertEqual(r_feishu_conf.status_code, 409)
        self.assertIn("仅本机", r_feishu_conf.json["error"])

        # Shared Obsidian vault outbound fence: blocked with 409 when meeting has local_only / restricted segments!
        vault_dir = self.root / "shared-vault"
        vault_dir.mkdir(parents=True, exist_ok=True)
        with self.store.transaction() as db:
            self.store._put(db, "wb_obsidian_grant", "vault-shared-1", {
                "id": "vault-shared-1",
                "owner": self.owner["id"],
                "project_id": self.project_id,
                "root": str(vault_dir),
                "shared": True,
                "enabled": True,
                "paused": False,
                "auto": False,
                "auto_since": None,
                "outputs": ["minutes"],
                "epoch": 1,
            })
            with self.assertRaises(Exception) as obs_ctx:
                self.wb.obsidian._scope(db, self.owner, m_f, "vault-shared-1", "minutes", False)
            self.assertEqual(getattr(obs_ctx.exception, "status", None), 409)

    # ------------------------------------------------------------------
    # 2. Ask Vera: Homophone Clarification, Evolution, Multi-Source,
    #    F6 Cross-Project Review + R4-B1/R4-B2/R4-M2 Hard Guards
    # ------------------------------------------------------------------
    def test_ask_evolution_multisource_f6_cross_project_and_r4_b1_b2_m2_guards(self):
        self._enable_assist(allow_history_default=True)

        # Seed 星桥: Nov 20 unapproved 4-server proposal + Nov 25 confirmed 3-server (due to load-test failure) + Dec 5 progress
        m_star_prop = self._create_ended_meeting(
            "星桥方案备选讨论",
            [("s1", "林工在备选讨论中提出要不星桥生产环境直接买 4 台服务器，会上未获批准。")],
            occurred_at="2026-11-20T10:00:00+08:00",
        )
        m_star_conf = self._create_ended_meeting(
            "星桥生产配置定案会",
            [("s1", "因为上次压测未过需要补采整机，星桥生产环境最终定为 3 台服务器，进场顺延两周。")],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        m_star_prog = self._create_ended_meeting(
            "星桥部署到货同步",
            [("s1", "星桥三台设备已到货，交付组计划下周安排部署。")],
            occurred_at="2026-12-05T11:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_prop,
            [{
                "id": "f-star-prop4",
                "modality": "proposed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "4 台服务器",
                "numeric_value": 4,
                "unit": "count",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-20T11:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_conf,
            [{
                "id": "f-star-conf3",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "server_count",
                "scope": "生产环境",
                "value": "3 台服务器",
                "numeric_value": 3,
                "unit": "count",
                "reason": "压测未过补采整机顺延两周",
                "source_root": "root-star",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-11-25T15:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_star_prog,
            [{
                "id": "f-star-prog",
                "modality": "progress",
                "kind": "action_item",
                "initiative": "星桥",
                "subject": "星桥服务器",
                "aspect_key": "deploy_progress",
                "scope": "生产环境",
                "value": "三台设备已到货，计划下周安排部署",
                "source_root": "root-star-prog",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
            known_at="2026-12-05T12:00:00+08:00",
        )

        # Attach local reference checklist document for multi-source comparison
        r_att = self.client.post(
            f"/live/v2/meetings/{m_star_conf}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("星桥生产集群应用服务器 2 台，预留单机扩展槽位。".encode("utf-8")), "星桥项目配置清单_v1.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att.status_code, 201)

        # Seed 青杉 (2nd independent project with retest delay) & 蓝鲸 (counterexample: load test passed once, board supply delay; ask-gated!)
        m_qs = self._create_ended_meeting(
            "青杉样机验收评审",
            [("s1", "因样机补测连续 48 小时温升复测项，青杉交验出厂窗口顺延 5 天。")],
            occurred_at="2026-11-18T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-qs-delay",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "青杉",
                "subject": "青杉样机",
                "aspect_key": "delivery_delay",
                "scope": "出厂前",
                "value": "补测连续 48 小时温升复测导致出厂顺延 5 天",
                "source_root": "root-qingshan",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        m_bw = self._create_ended_meeting(
            "蓝鲸二期架构对齐",
            [("s1", "蓝鲸二期压测一次通过，延期原因为上游板卡到货排期顺延一周。")],
            occurred_at="2026-12-10T15:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_bw,
            [{
                "id": "f-bw-counter",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "蓝鲸",
                "subject": "蓝鲸二期",
                "aspect_key": "delivery_delay",
                "scope": "二期",
                "value": "压测一次通过，上游板卡到货顺延一周",
                "source_root": "root-bluewhale",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        # Set 蓝鲸 history policy to per-ask ("allowed": False, "excluded": False -> ask_pending!)
        r_bw_pol = self.client.put(
            f"/live/v2/settings/memory/history/{m_bw}",
            headers=self.owner_h,
            json={"allowed": False, "excluded": False, "recipient_id": self.rid},
        )
        self.assertEqual(r_bw_pol.status_code, 200)

        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]

        # (A) Homophone query ("新桥部署完成了吗？") -> neutral clarification, ZERO 星桥 quote/value leaked!
        r_homo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "新桥部署完成了吗？"},
        ).json
        self.assertEqual(r_homo["ask_kind"], "disambiguate")
        self.assertTrue(r_homo["clarification_required"])
        self.assertNotIn("已到货", r_homo["answer"])
        self.assertNotIn("3 台", r_homo["answer"])

        # (B) Evolution query ("星桥之前是不是定过四台？") -> distinguishes proposed 4 vs confirmed 3
        r_evo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥之前是不是定过四台？"},
        ).json
        self.assertEqual(r_evo["ask_kind"], "evolution")
        self.assertIn("提议", r_evo["answer"])
        self.assertIn("未见", r_evo["answer"])
        self.assertIn("3 台服务器", r_evo["answer"])

        # Progress query ("星桥部署完成了吗？") -> reports arrival without fabricating completion!
        r_prog = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥部署完成了吗？"},
        ).json
        self.assertIn("已到货", r_prog["answer"])
        self.assertIn("暂未找到部署完成和复测通过记录", r_prog["answer"])

        # (C) Multi-source comparison (PDF/checklist vs meeting) -> side-by-side + non-adjudication legal caveat
        r_ms = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "配置清单和会上说的数量一样吗？"},
        ).json
        self.assertEqual(r_ms["ask_kind"], "multisource_comparison")
        self.assertIsNotNone(r_ms["document_evidence"])
        self.assertIsNotNone(r_ms["meeting_evidence"])
        self.assertIn("不代作法律效力裁定", r_ms["legal_boundary_caveat"])

        # (D) F6 Cross-Project Review + F6 Four Nos + R4-B1 (turn_id, meeting_id, purpose) One-Time Grant Isolation
        with self.store.read_transaction() as db:
            fact_cnt_before = db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_memory_fact'").fetchone()[0]
            issue_cnt_before = db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_memory_issue'").fetchone()[0]

        r_cp1 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        self.assertEqual(r_cp1["ask_kind"], "cross_project_review")
        # 蓝鲸 is ask_pending -> NOT included before per-turn grant; 星桥 + 青杉 (2 independent source_roots) form 1 recurring pattern!
        self.assertEqual(r_cp1["authorization_scope_label"], "全部已获准（2 个项目）")
        self.assertEqual(len(r_cp1["recurring_patterns"]), 1)
        self.assertEqual(r_cp1["recurring_patterns"][0]["independent_case_count"], 2)
        self.assertEqual(r_cp1["counterexamples"], [])
        self.assertNotIn("板卡", json.dumps(r_cp1, ensure_ascii=False))
        self.assertEqual(len(r_cp1["pending_grant_meetings"]), 1)
        self.assertEqual(r_cp1["pending_grant_meetings"][0]["meeting_id"], m_bw)
        turn1_id = r_cp1["turn_id"]

        # R4-B1: Cross-purpose grant attempt on turn1 must be rejected with 409!
        r_wrong_purpose = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "turn_id": turn1_id,
                "grant_meeting_id": m_bw,
                "grant_purpose": "evolution_ask",
            },
        )
        self.assertEqual(r_wrong_purpose.status_code, 409)

        # Granting 蓝鲸 for (turn1_id, m_bw, "cross_project_ask") includes 蓝鲸 counterexample on Turn 1!
        r_cp1_granted = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "turn_id": turn1_id,
                "grant_meeting_id": m_bw,
                "grant_purpose": "cross_project_ask",
            },
        ).json
        self.assertEqual(r_cp1_granted["authorization_scope_label"], "全部已获准（3 个项目）")
        self.assertEqual(len(r_cp1_granted["counterexamples"]), 1)
        self.assertEqual(r_cp1_granted["counterexamples"][0]["initiative"], "蓝鲸")

        # R4-B1 Non-inheritance: a brand-new Turn 2 MUST NOT inherit Turn 1's one-time grant for 蓝鲸!
        r_cp2 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        self.assertNotEqual(r_cp2["turn_id"], turn1_id)
        self.assertEqual(r_cp2["authorization_scope_label"], "全部已获准（2 个项目）")
        self.assertEqual(r_cp2["counterexamples"], [])
        self.assertNotIn("板卡", json.dumps(r_cp2, ensure_ascii=False))

        # F6 Four Nos verification: ZERO new memory/issue rows persisted by cross-project review
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_memory_fact'").fetchone()[0],
                fact_cnt_before,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_memory_issue'").fetchone()[0],
                issue_cnt_before,
            )

        # R4-B2 + < 2 independent cases: excluding 青杉 leaves only 1 case (星桥) -> refuses recurring-pattern induction!
        self.wb.business_memory.exclude(self.owner, m_qs, True)
        r_cp_single = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        self.assertEqual(r_cp_single["recurring_patterns"], [])
        self.assertIn("不足两个独立案例", r_cp_single["answer"])
        self.assertNotIn("48 小时温升", json.dumps(r_cp_single, ensure_ascii=False))

        # R4-M2: Excluding/deleting 星桥's decisive 3-server meeting while keeping Nov 20 proposal ->
        # Evolution query surfaces "依据失效 · 当前无法确认" with priority over active/superseded/revoked!
        self.wb.business_memory.exclude(self.owner, m_star_conf, True)
        r_evo_inv = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "星桥之前是不是定过四台？"},
        ).json
        self.assertEqual(r_evo_inv["ask_kind"], "evolution")
        self.assertTrue(r_evo_inv["source_invalidated"])
        self.assertEqual(r_evo_inv["status_badge"], "依据失效 · 当前无法确认")
        self.assertIn("依据失效 · 当前无法确认", r_evo_inv["answer"])
        self.assertNotIn("3 台服务器", r_evo_inv["answer"])

    # ------------------------------------------------------------------
    # 3. Orthogonal F6 Matrix: Same source_root Dedup, Scope Filter,
    #    Display Shared Redaction & M30 Legacy Consent Block
    # ------------------------------------------------------------------
    def test_f6_same_source_root_dedup_scope_filter_and_legacy_consent_matrix(self):
        self._enable_assist(allow_history_default=True)
        # Two meetings sharing the SAME source_root (e.g. re-imported duplicate recording) must NOT count as 2 independent cases!
        m_dup1 = self._create_ended_meeting(
            "星桥压测复盘一",
            [("s1", "因压测未过需要补采设备，交付顺延一周。")],
            occurred_at="2026-11-10T10:00:00+08:00",
        )
        m_dup2 = self._create_ended_meeting(
            "星桥压测复盘副本导入",
            [("s1", "因压测未过需要补采设备，交付顺延一周。")],
            occurred_at="2026-11-10T10:00:00+08:00",
        )
        for idx, mid in enumerate((m_dup1, m_dup2), 1):
            self.wb.business_memory.ingest_v11_facts(
                self.owner,
                mid,
                [{
                    "id": f"f-same-root-{idx}",
                    "modality": "confirmed",
                    "kind": "decision",
                    "initiative": f"星桥副本{idx}",
                    "subject": f"星桥副本{idx}",
                    "aspect_key": "delivery_delay",
                    "scope": "生产环境",
                    "value": "压测未过导致顺延一周",
                    "source_root": "identical-audio-digest-root",
                    "evidence_ids": [1],
                }],
                recipient_id=self.rid,
            )

        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]
        r_dup = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        self.assertEqual(r_dup["ask_kind"], "cross_project_review")
        self.assertEqual(r_dup["recurring_patterns"], [])
        self.assertIn("不足两个独立案例", r_dup["answer"])

        # Add a genuinely independent 2nd source_root (青杉) + 3rd counterexample (蓝鲸), then narrow via scope_initiatives
        m_qs = self._create_ended_meeting(
            "青杉温升复盘",
            [("s1", "因温升复测未过补测，青杉顺延五天。")],
            occurred_at="2026-11-18T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_qs,
            [{
                "id": "f-indep-qs",
                "modality": "confirmed",
                "kind": "rule",
                "initiative": "青杉",
                "subject": "青杉",
                "aspect_key": "delivery_delay",
                "scope": "出厂",
                "value": "温升复测未过顺延五天",
                "source_root": "independent-qingshan-root",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        m_bw = self._create_ended_meeting(
            "蓝鲸交付复盘",
            [("s1", "蓝鲸压测一次通过，上游板卡排期顺延。")],
            occurred_at="2026-12-01T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_bw,
            [{
                "id": "f-indep-bw",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "蓝鲸",
                "subject": "蓝鲸",
                "aspect_key": "delivery_delay",
                "scope": "二期",
                "value": "压测一次通过，上游板卡顺延",
                "source_root": "independent-bluewhale-root",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        r_filtered = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "question": "过去几个项目延期，哪些原因反复出现？",
                "scope_initiatives": ["星桥副本1", "青杉"],
            },
        ).json
        self.assertEqual(len(r_filtered["recurring_patterns"]), 1)
        self.assertEqual(r_filtered["counterexamples"], [])
        self.assertEqual(r_filtered["authorization_scope_label"], "已筛选范围（2 个已获准项目）")

        # Shared display redaction on Ask
        r_shared = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？", "display_shared": True},
        ).json
        self.assertEqual(r_shared["ask_kind"], "display_shared_redacted")
        self.assertNotIn("青杉", json.dumps(r_shared, ensure_ascii=False))

        # Switching to M30 legacy scope blocks F6 cross-project review with consent_required=True
        self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_h,
            json={
                "recipient_id": self.rid,
                "enabled": True,
                "realtime": True,
                "history": True,
                "keep_legacy_scope": True,
            },
        )
        r_m30 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        self.assertTrue(r_m30["consent_required"])
        self.assertNotIn("青杉", r_m30["answer"])

        # Re-enable assist and verify explicit `aspect_key="counterexample"` & on-time zero-delay counterexamples (M47)
        self._enable_assist(allow_history_default=True)
        m_ontime = self._create_ended_meeting(
            "翠竹按期上线复盘",
            [("s1", "翠竹批处理提前使用模拟桩联调按期零延误上线。")],
            occurred_at="2026-12-02T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_ontime,
            [{
                "id": "f-bamboo-counter",
                "modality": "progress",
                "kind": "action_item",
                "initiative": "翠竹",
                "subject": "翠竹",
                "issue_id": "bamboo-cutover-ontime",
                "aspect_key": "counterexample",
                "scope": "production",
                "value": "提前使用模拟桩联调按期上线",
                "source_root": "root-bamboo-4",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        r_m47 = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目暂停或顺延，有哪些重复出现的原因及反例？"},
        ).json
        self.assertGreaterEqual(len(r_m47["recurring_patterns"]), 1)
        self.assertTrue(any(c["initiative"] == "翠竹" for c in r_m47["counterexamples"]), r_m47["counterexamples"])

    # ------------------------------------------------------------------
    # 4. Stage 3.5 Interrogate + Carbon L4 Counterexamples:
    #    Recursive strip_private_continuity, B2b/B2c display_shared
    #    Ask & Minutes ETag/personal isolation, B5a/B5b/B5c + _history_policy,
    #    and M2b single-use one-time grant consumption
    # ------------------------------------------------------------------
    def test_stage35_interrogate_b2bc_b5abc_m2b_and_recursive_strip_guards(self):
        # 1) Carbon: Deep recursive strip_private_continuity across nested dicts, lists, and tuples
        nested_payload = {
            "title": "公开纪要",
            "sections": {
                "focus": [
                    {
                        "id": "f1",
                        "text": "保留公开条目",
                        "continuity": {"secret": "剥离1"},
                        "nested_tuple": ({"private_delta": "剥离2", "public": "保留2"},),
                    }
                ],
            },
            "meta": {"wrapper": {"pre_meeting_summary": "剥离3", "active_reminders": ["剥离4"], "ok": True}},
        }
        cleaned = strip_private_continuity(nested_payload)
        dumped_cleaned = json.dumps(cleaned, ensure_ascii=False)
        for bad in ("剥离1", "剥离2", "剥离3", "剥离4", "private_delta", "pre_meeting_summary", "active_reminders"):
            self.assertNotIn(bad, dumped_cleaned)
        self.assertEqual(cleaned["sections"]["focus"][0]["text"], "保留公开条目")
        self.assertEqual(cleaned["sections"]["focus"][0]["nested_tuple"][0]["public"], "保留2")
        self.assertTrue(cleaned["meta"]["wrapper"]["ok"])

        self._enable_assist(allow_history_default=True)
        m_pub = self._create_ended_meeting(
            "银杏方案定案会",
            [("s1", "银杏核心库最终确定采用 6 台存储节点。")],
            occurred_at="2026-12-03T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_pub,
            [{
                "id": "f-ginkgo-6",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "银杏",
                "subject": "银杏存储",
                "issue_id": "ginkgo-storage-nodes",
                "aspect_key": "node_count",
                "scope": "生产环境",
                "value": "6 台存储节点",
                "numeric_value": 6,
                "unit": "count",
                "source_root": "root-ginkgo",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )

        # 2) B2c: GET /live/v2/meetings/<mid>/minutes?display_shared=1 isolates ETag (no 304 poisoning),
        #    redacts title, disables editable, and blocks/clears section=personal, materials & personal-notes!
        self.wb.capabilities["minutes_v2"] = True
        r_att_pub = self.client.post(
            f"/live/v2/meetings/{m_pub}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("内部预算底牌八十万。".encode("utf-8")), "银杏内部参考.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_pub.status_code, 201)
        r_note = self.client.put(
            f"/live/v2/meetings/{m_pub}/personal-notes/note-1",
            headers=self.owner_h,
            json={"expected_revision": 0, "text": "仅主持人私人手记：预算底牌八十万"},
        )
        self.assertIn(r_note.status_code, (200, 201))

        r_min_norm = self.client.get(f"/live/v2/meetings/{m_pub}/minutes?section=materials", headers=self.owner_h)
        self.assertEqual(r_min_norm.status_code, 200)
        self.assertEqual(r_min_norm.json["title"], "银杏方案定案会")
        self.assertGreaterEqual(len(r_min_norm.json["items"]), 1)
        etag_norm = r_min_norm.headers.get("ETag")
        self.assertTrue(etag_norm)

        r_min_shared = self.client.get(
            f"/live/v2/meetings/{m_pub}/minutes?section=materials&display_shared=1",
            headers={**self.owner_h, "If-None-Match": etag_norm},
        )
        self.assertEqual(r_min_shared.status_code, 200)
        self.assertNotEqual(r_min_shared.headers.get("ETag"), etag_norm)
        self.assertEqual(r_min_shared.json["title"], "当前会议（共享展示）")
        self.assertFalse(r_min_shared.json["editable"])
        self.assertEqual(r_min_shared.json["items"], [])
        self.assertNotIn("银杏内部参考", json.dumps(r_min_shared.json, ensure_ascii=False))

        r_pers_shared = self.client.get(
            f"/live/v2/meetings/{m_pub}/minutes?section=personal&display_shared=1",
            headers=self.owner_h,
        )
        self.assertEqual(r_pers_shared.status_code, 200)
        self.assertEqual(r_pers_shared.json["title"], "当前会议（共享展示）")
        self.assertEqual(r_pers_shared.json["items"], [])

        r_notes_shared = self.client.get(
            f"/live/v2/meetings/{m_pub}/personal-notes?display_shared=1",
            headers=self.owner_h,
        )
        self.assertEqual(r_notes_shared.status_code, 200)
        self.assertEqual(r_notes_shared.json["notes"], [])
        self.assertNotIn("八十万", json.dumps(r_notes_shared.json, ensure_ascii=False))

        # 3) B2b: Top-of-ask() display_shared interception blocks outbound model even when VERA_MEMORY_EVOLUTION_V2=0
        #    AND source_refs are attached!
        sid = self.client.post("/live/v2/ask/session", headers=self.owner_h, json={}).json["session_id"]
        in_sid = self.client.post(f"/live/v2/meetings/{m_pub}/ask/session", headers=self.owner_h, json={}).json["session_id"]
        with (
            unittest.mock.patch.dict("os.environ", {"VERA_MEMORY_EVOLUTION_V2": "0"}),
            unittest.mock.patch("live.meeting_ask.TextModel", side_effect=AssertionError("outbound model must not run")),
        ):
            r_b2b = self.client.post(
                f"/live/v2/meetings/{m_pub}/ask",
                headers=self.owner_h,
                json={
                    "session_id": in_sid,
                    "question": "总结一下银杏核心库配置",
                    "display_shared": True,
                    "source_refs": [{"segment_id": "s1", "revision": 1}],
                },
            )
            self.assertEqual(r_b2b.status_code, 200)
            self.assertEqual(r_b2b.json["ask_kind"], "display_shared_redacted")
            self.assertNotIn("6 台", json.dumps(r_b2b.json, ensure_ascii=False))

        # 4) B5a + Carbon _history_policy: Saved V3.1 evolution turn reloads when valid, and immediately degrades to
        #    status="forgotten" (empty citations & answer) when cited meeting enters local_only, is excluded, or consent revokes!
        r_evo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "银杏之前是不是定过八台？"},
        ).json
        self.assertEqual(r_evo["ask_kind"], "evolution")
        self.assertIn("6 台存储节点", r_evo["answer"])
        evo_tid = r_evo["turn_id"]

        self.wb.meeting_ask.sessions.clear()
        reloaded_ok = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_ok = next(t for t in reloaded_ok["turns"] if t["turn_id"] == evo_tid)
        self.assertEqual(t_ok["status"], "local")
        self.assertIn("6 台存储节点", t_ok["answer"])

        # Switch m_pub into local_only -> _history_policy & history_settings immediately mark excluded=True, allowed=False,
        # and GET /live/v2/ask/session/<sid> dynamically degrades t_ok to forgotten!
        with self.store.transaction() as db:
            m_doc = self.store._get(db, "wb_meeting", m_pub)
            m_doc["local_only"] = {"active": True}
            self.store._put(db, "wb_meeting", m_pub, m_doc)
        hist_cfg = self.client.get("/live/v2/settings/memory/history", headers=self.owner_h).json
        m_pub_hist = next(m for m in hist_cfg["meetings"] if m["meeting_id"] == m_pub)
        self.assertTrue(m_pub_hist["excluded"])
        self.assertFalse(m_pub_hist["allowed"])

        self.wb.meeting_ask.sessions.clear()
        reloaded_lo = self.client.get(f"/live/v2/ask/session/{sid}", headers=self.owner_h).json
        t_lo = next(t for t in reloaded_lo["turns"] if t["turn_id"] == evo_tid)
        self.assertEqual(t_lo["status"], "forgotten")
        self.assertEqual(t_lo["citations"], [])
        self.assertNotIn("6 台存储节点", json.dumps(t_lo, ensure_ascii=False))

        # 5) B5b: Homophone disambiguation NEVER leaks initiative names from local_only / excluded / unauthorized meetings!
        m_priv_homo = self._create_ended_meeting(
            "青鸾内控会",
            [("s1", "青鸾专线采用双链路加密。")],
            occurred_at="2026-12-05T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_priv_homo,
            [{
                "id": "f-qingluan-priv",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "青鸾",
                "subject": "青鸾专线",
                "aspect_key": "network_link",
                "scope": "生产",
                "value": "双链路加密",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        self.wb.business_memory.exclude(self.owner, m_priv_homo, True)
        with unittest.mock.patch("live.meeting_ask.TextModel") as mock_tm:
            # Excluded meeting's name "青鸾" must NOT trigger homophone disambiguation on "清峦"!
            mock_inst = mock_tm.return_value
            mock_inst.sessions = None
            r_homo_check = self.client.post(
                "/live/v2/ask",
                headers=self.owner_h,
                json={"session_id": sid, "question": "清峦之前是不是定过单链路？"},
            )
            self.assertNotIn("青鸾", json.dumps(r_homo_check.json, ensure_ascii=False))

        # 6) B5c: is_multisource blocks attachments from local_only / excluded meetings AND enforces consent_mode!
        m_lo_doc = self._create_ended_meeting(
            "玄武仅本机资料会",
            [("s1", "玄武现场核对配置。")],
            occurred_at="2026-12-06T10:00:00+08:00",
        )
        r_att_lo = self.client.post(
            f"/live/v2/meetings/{m_lo_doc}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("玄武绝密清单记载：核心交换机 88 台。".encode("utf-8")), "玄武绝密清单.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att_lo.status_code, 201)
        with self.store.transaction() as db:
            m_lo_obj = self.store._get(db, "wb_meeting", m_lo_doc)
            m_lo_obj["local_only"] = {"active": True}
            self.store._put(db, "wb_meeting", m_lo_doc, m_lo_obj)
        r_ms_lo = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "配置清单和会上说的数量一样吗？"},
        ).json
        self.assertNotIn("88 台", json.dumps(r_ms_lo, ensure_ascii=False))
        self.assertNotIn("玄武绝密清单", json.dumps(r_ms_lo, ensure_ascii=False))

        # 7) M2b: Single-use consumption of turn_one_time_grants + 409 on forgotten/cancelled turn continuation
        with self.store.transaction() as db:
            m_doc = self.store._get(db, "wb_meeting", m_pub)
            m_doc.pop("local_only", None)
            self.store._put(db, "wb_meeting", m_pub, m_doc)
        m_ask_once = self._create_ended_meeting(
            "朱雀单次授权复盘",
            [("s1", "朱雀压测一次通过，上游板卡顺延三天。")],
            occurred_at="2026-12-08T10:00:00+08:00",
        )
        self.wb.business_memory.ingest_v11_facts(
            self.owner,
            m_ask_once,
            [{
                "id": "f-zhuque-once",
                "modality": "confirmed",
                "kind": "decision",
                "initiative": "朱雀",
                "subject": "朱雀",
                "aspect_key": "delivery_delay",
                "scope": "生产",
                "value": "压测一次通过，上游板卡顺延三天",
                "source_root": "root-zhuque",
                "evidence_ids": [1],
            }],
            recipient_id=self.rid,
        )
        self.client.put(
            f"/live/v2/settings/memory/history/{m_ask_once}",
            headers=self.owner_h,
            json={"allowed": False, "excluded": False, "recipient_id": self.rid},
        )
        r_cp_init = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={"session_id": sid, "question": "过去几个项目延期，哪些原因反复出现？"},
        ).json
        cp_tid = r_cp_init["turn_id"]
        self.assertTrue(any(p["meeting_id"] == m_ask_once for p in r_cp_init["pending_grant_meetings"]))

        # Grant once -> succeeds for that exact call
        r_cp_once = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "turn_id": cp_tid,
                "grant_meeting_id": m_ask_once,
                "grant_purpose": "cross_project_ask",
            },
        ).json
        self.assertIn("朱雀", r_cp_once["authorized_initiatives"])

        # Subsequent continuation on the SAME turn_id without re-granting must NOT retain the consumed one-time grant!
        r_cp_replay = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "turn_id": cp_tid,
                "scope_initiatives": ["朱雀"],
            },
        ).json
        self.assertNotIn("朱雀", r_cp_replay["authorized_initiatives"])
        self.assertEqual(r_cp_replay["counterexamples"], [])

        # Once a turn is forgotten, continuing on turn_id raises 409!
        self.wb.meeting_ask.forget_meeting(m_pub)
        r_dead_turn = self.client.post(
            "/live/v2/ask",
            headers=self.owner_h,
            json={
                "session_id": sid,
                "turn_id": cp_tid,
                "scope_initiatives": ["银杏"],
            },
        )
        self.assertEqual(r_dead_turn.status_code, 409)


if __name__ == "__main__":
    unittest.main()

