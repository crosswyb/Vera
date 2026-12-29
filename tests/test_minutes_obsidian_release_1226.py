"""Synthetic regression tests for Minutes v2 & Obsidian candidate enablement and 840cecf review fixes (#10-#13)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from live.minutes_pipeline import PUBLISHABLE_FIELD_LABELS, ScanPage, generate
from live.workbench_api import resolve_minutes_v2_enabled
from live.workbench_cli import _existing_speaker_cleanup_config, _minutes_authority_config
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class CandidateGateAndIsolation1226Tests(unittest.TestCase):
    def test_resolve_minutes_v2_enabled_truth_table_and_cleanup_isolation(self):
        self.assertTrue(resolve_minutes_v2_enabled({}, testing=False))
        self.assertFalse(resolve_minutes_v2_enabled({}, testing=True))
        self.assertTrue(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": "   "}, testing=False))
        self.assertFalse(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": "   "}, testing=True))
        for off in ("0", "false", "FALSE", "no", " No "):
            self.assertFalse(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": off}, testing=False))
            self.assertFalse(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": off}, testing=True))
        for on in ("1", "true", "TRUE", "yes", "custom"):
            self.assertTrue(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": on}, testing=False))
            self.assertTrue(resolve_minutes_v2_enabled({"VERA_MINUTES_V2": on}, testing=True))

        # --existing-speaker-cleanup must isolate minutes_v2=False even if VERA_MINUTES_V2=1.
        if sys.platform == "darwin":
            tmp_ws = Path("/private/tmp") / (
                "vera-speaker-app-qa-" + __import__("uuid").uuid4().hex[:12]
            )
            tmp_ws.mkdir(mode=0o700)
            self.addCleanup(
                lambda: __import__("shutil").rmtree(tmp_ws, ignore_errors=True)
            )
            st_dir = tmp_ws / "state"
            out_dir = tmp_ws / "meetings"
            st_dir.mkdir(mode=0o700)
            out_dir.mkdir(mode=0o700)
            marker = tmp_ws / ".vera-speaker-qa-v1"
            marker.write_bytes(b"a" * 40 + b"\n")
            marker.chmod(0o600)
            db_file = st_dir / "workbench.sqlite3"
            db_file.write_bytes(b"")
            db_file.chmod(0o600)
            args = SimpleNamespace(state_dir=st_dir, output_root=out_dir)
            cleanup_cfg = _existing_speaker_cleanup_config(args, db_file)
            self.assertIs(cleanup_cfg["WORKBENCH_CAPABILITIES"]["minutes_v2"], False)
            with patch.dict(os.environ, {"VERA_MINUTES_V2": "1"}, clear=False):
                cleanup_app = create_app(
                    db_file,
                    {
                        "WORKBENCH_ROOT": out_dir,
                        **_minutes_authority_config(db_file),
                        **cleanup_cfg,
                    },
                )
                cleanup_wb = cleanup_app.extensions["workbench"]
                self.addCleanup(cleanup_wb.store.close)
                self.assertFalse(cleanup_wb.capabilities["minutes_v2"])
                self.assertFalse(hasattr(cleanup_wb, "obsidian"))
                self.assertFalse((tmp_ws / "state-minutes-restore-authority").exists())

    def test_non_testing_default_on_v2_zero_readonly_fallback_call_limit_and_v1_continuity(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        db_path = root / "state" / "workbench.sqlite3"
        out_root = root / "meetings"

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VERA_MINUTES_V2", None)
            app = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": out_root,
                    "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
                    "WORKBENCH_CAPABILITIES": {
                        "model_enabled": True,
                        "search_enabled": False,
                        "model_request_limit": None,
                    },
                    **_minutes_authority_config(db_path),
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            if hasattr(wb, "obsidian"):
                self.addCleanup(wb.obsidian.close)
            self.assertTrue(wb.capabilities["minutes_v2"])
            self.assertTrue(hasattr(wb, "obsidian"))
            self.assertTrue((root / "state-minutes-restore-authority").is_dir())

            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [
                wb.store.authenticate(m["token"]) for m in seed["members"]
            ]
            h = {"Authorization": "Bearer fixture-owner-0"}

            # 1. Build a V2 meeting under candidate default=True.
            mid_v2 = wb.create(
                owner, NewMeeting(title="候选默认开闸会", data_scope="synthetic")
            )["id"]
            quote = "你牵头，下周提交验收报告。"
            wb.utterance(owner, mid_v2, Utterance(text=quote, segment_id="s1"))
            wb.control(owner, mid_v2, "end")
            work = wb.summary_work(agent)
            self.assertIsNotNone(work)
            self.assertTrue(work.get("minutes_v2_requested"))
            self.assertNotIn("card_hints", work)

            def v2_model(system, data, contract, validate, **kw):
                src = {"span": 1, "quote": quote}
                if contract is ScanPage:
                    return validate(
                        contract.model_validate(
                            {
                                "coverage": [1],
                                "claims": [
                                    {
                                        "kind": "action",
                                        "text": "提交验收报告",
                                        "state": "assigned",
                                        "topic": "验收",
                                        "refs": [src],
                                        "fields": [
                                            {"field": "deliverable", "value": "提交验收报告", "refs": [src]},
                                            {"field": "due", "value": "下周", "refs": [src]},
                                        ],
                                    }
                                ],
                            }
                        )
                    )
                return validate(
                    contract.model_validate(
                        {
                            "verdicts": [
                                {
                                    "candidate": 1,
                                    "disposition": "retain",
                                    "supported_text": "提交验收报告",
                                    "supported_fields": ["deliverable", "due"],
                                    "verified_state": "assigned",
                                    "evidence": [src],
                                    "emphasis": True,
                                }
                            ]
                        }
                    )
                )

            wb.finish_summary(agent, work, generate(v2_model, work))

            # 2. Seed an N-1 V1 meeting summary file and perturb mtime/ctime/xattr.
            mid_v1 = wb.create(
                owner, NewMeeting(title="存量旧版纪要会", data_scope="synthetic")
            )["id"]
            wb.utterance(owner, mid_v1, Utterance(text="历史会议已确认采用方案甲。", segment_id="v1s1"))
            with wb.store.transaction() as db:
                m1 = wb._meeting(db, owner, mid_v1)
                m1["state"] = "ended"
                v1_result = {
                    "overview": "历史会议确认采用方案甲。",
                    "topics": [],
                    "decisions": [
                        {
                            "text": "采用方案甲",
                            "source_refs": [
                                {
                                    "segment_id": "manual:" + owner["id"] + ":v1s1",
                                    "revision": 1,
                                    "quote": "历史会议已确认采用方案甲。",
                                }
                            ],
                        }
                    ],
                    "actions": [],
                    "open_questions": [],
                }
                m1["summary"] = {"state": "completed", "result": v1_result, "has_result": True}
                wb._publish_summary(m1, "# 存量旧版纪要会 · 会议纪要\n\n采用方案甲\n")
                wb._save(db, m1)
                v1_file = wb.writer_for(m1).path(m1["base_files"]["summary"]["path"])
            os.utime(v1_file, None)
            if hasattr(os, "setxattr"):
                try:
                    os.setxattr(v1_file, b"user.vera_probe", b"1")
                except OSError:
                    pass
            self.assertIn("采用方案甲", wb.meeting_file(owner, mid_v1, "summary")["content"])

            wb.obsidian.close()
            wb.store.close()

        # 3. Restart with VERA_MINUTES_V2=0 -> read-only fallback preserves existing V2 facts.
        with patch.dict(os.environ, {"VERA_MINUTES_V2": "0"}, clear=False):
            app_ro = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": out_root,
                    **_minutes_authority_config(db_path),
                },
            )
            wb_ro = app_ro.extensions["workbench"]
            self.addCleanup(wb_ro.store.close)
            if hasattr(wb_ro, "obsidian"):
                self.addCleanup(wb_ro.obsidian.close)
            self.assertFalse(wb_ro.capabilities["minutes_v2"])
            self.assertFalse(hasattr(wb_ro, "obsidian"))
            c_ro = app_ro.test_client()
            ro_page = c_ro.get(
                f"/live/v2/meetings/{mid_v2}/minutes?section=actions", headers=h
            )
            self.assertEqual(ro_page.status_code, 200)
            self.assertTrue(ro_page.json["read_only"])
            self.assertEqual(ro_page.json["items"][0]["text"], "提交验收报告")
            self.assertEqual(
                c_ro.post(
                    f"/live/v2/meetings/{mid_v2}/minutes/runs", headers=h, json={}
                ).status_code,
                404,
            )
            self.assertIn(
                "采用方案甲", wb_ro.meeting_file(owner, mid_v1, "summary")["content"]
            )
            wb_ro.store.close()

        # 4. Restart with finite model_request_limit=6 and a long multi-batch meeting -> fast-fail before 1st call.
        with patch.dict(os.environ, {"VERA_MINUTES_V2": "1"}, clear=False):
            app_lim = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": out_root,
                    "WORKBENCH_CAPABILITIES": {
                        "model_enabled": True,
                        "search_enabled": False,
                        "model_request_limit": 6,
                    },
                    **_minutes_authority_config(db_path),
                },
            )
            wb_lim = app_lim.extensions["workbench"]
            self.addCleanup(wb_lim.store.close)
            if hasattr(wb_lim, "obsidian"):
                self.addCleanup(wb_lim.obsidian.close)
            mid_long = wb_lim.create(
                owner, NewMeeting(title="长会议额度前置拦截", data_scope="synthetic")
            )["id"]
            chunk = "合成长段落用于跨分片容量预算校验，不包含任何真实业务内容。" * 25
            for idx in range(1, 40):
                wb_lim.utterance(
                    owner,
                    mid_long,
                    Utterance(text=f"第{idx}段：{chunk}", segment_id=f"lg-{idx}"),
                )
            wb_lim.control(owner, mid_long, "end")
            claimed = wb_lim.summary_work(agent)
            self.assertTrue(claimed["draft_only"])
            wb_lim.cancel_minutes(owner, mid_long, claimed["meeting"]["summary"]["generation"])
            wb_lim.retry_summary(owner, mid_long, regenerate=True, v2=True)
            self.assertIsNone(wb_lim.summary_work(agent))
            c_lim = app_lim.test_client()
            lim_page = c_lim.get(
                f"/live/v2/meetings/{mid_long}/minutes?section=focus", headers=h
            ).json
            self.assertEqual(lim_page["state"], "failed")
            self.assertEqual(
                lim_page["generation_issue"]["code"],
                "minutes_call_limit_insufficient",
            )

            # 5. Disputed segments must be counted in V2 finite call-limit pre-check too.
            mid_disp = wb_lim.create(
                owner, NewMeeting(title="含争议段长会议额度拦截", data_scope="synthetic")
            )["id"]
            wb_lim.utterance(
                owner, mid_disp, Utterance(text="正常首段用于锚定。", segment_id="ok-1")
            )
            for idx in range(1, 40):
                wb_lim.utterance(
                    owner,
                    mid_disp,
                    Utterance(text=f"争议第{idx}段：{chunk}", segment_id=f"dp-{idx}"),
                )
            with wb_lim.store.transaction() as db:
                for idx in range(1, 40):
                    key = f"{mid_disp}:manual:{owner['id']}:dp-{idx}"
                    seg = wb_lim.store._get(db, "wb_segment", key)
                    seg["transcript_disputed"] = True
                    wb_lim.store._put(db, "wb_segment", key, seg)
            wb_lim.control(owner, mid_disp, "end")
            claimed = wb_lim.summary_work(agent)
            self.assertTrue(claimed["draft_only"])
            wb_lim.cancel_minutes(owner, mid_disp, claimed["meeting"]["summary"]["generation"])
            wb_lim.retry_summary(owner, mid_disp, regenerate=True, v2=True)
            self.assertIsNone(wb_lim.summary_work(agent))
            disp_page = c_lim.get(
                f"/live/v2/meetings/{mid_disp}/minutes?section=focus", headers=h
            ).json
            self.assertEqual(disp_page["state"], "failed")
            self.assertEqual(
                disp_page["generation_issue"]["code"],
                "minutes_call_limit_insufficient",
            )


class MinutesObsidianSpecs1226Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = create_app(
            self.root / "state" / "workbench.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        self.addCleanup(self.wb.obsidian.close)
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.client = self.app.test_client()
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.native_h = {
            **self.h,
            "X-ZSJH-Speech-Token": "synthetic-native-token",
        }
        self.vault = self.root / "vaults" / "SpecVault"
        self.vault.mkdir(parents=True)
        (self.vault / ".obsidian").mkdir()
        sel = self.client.post(
            "/live/v2/vaults/native-select",
            headers=self.native_h,
            json={"path": str(self.vault)},
        )
        self.assertEqual(sel.status_code, 200, sel.json)
        self.vid = sel.json["vault"]["id"]

    def _configure_vault(self, **fields):
        current = self.wb.obsidian.list(self.owner)["vaults"][0]
        return self.wb.obsidian.configure(
            self.owner, self.vid, {"expected_epoch": current["epoch"], **fields}
        )

    def test_issue_10_shared_23_field_labels_and_private_role_filtering(self):
        self.assertEqual(len(PUBLISHABLE_FIELD_LABELS), 23)
        for key in ("quantity", "polarity", "question", "limitation", "evidence"):
            self.assertIn(key, PUBLISHABLE_FIELD_LABELS)

        mid = self.wb.create(
            self.owner, NewMeeting(title="字段导出核验会", data_scope="synthetic")
        )["id"]
        quote = "明确不采用旧接口，研发乙组协助推进，分3批次交付验证包。"
        self.wb.utterance(self.owner, mid, Utterance(text=quote, segment_id="s1"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)

        def model(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": quote}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "action",
                                    "text": "推进验证包交付",
                                    "state": "assigned",
                                    "topic": "交付",
                                    "refs": [src],
                                    "fields": [
                                        {"field": "quantity", "value": "3批次", "refs": [src]},
                                        {
                                            "field": "polarity",
                                            "value": "不采用旧接口",
                                            "refs": [src],
                                        },
                                        {"field": "assist", "value": "研发乙组", "refs": [src]},
                                    ],
                                }
                            ],
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_text": "推进验证包交付",
                                "supported_fields": ["quantity", "polarity", "assist"],
                                "verified_state": "assigned",
                                "evidence": [src],
                                "emphasis": True,
                            }
                        ]
                    }
                )
            )

        self.wb.finish_summary(self.agent, work, generate(model, work))
        page = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        fid = page["items"][0]["id"]
        r = self.client.post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=self.h,
            json={
                "key": "lead-self",
                "action": "confirm",
                "expected_revision": page["revision"],
                "fact_id": fid,
                "field": "lead",
                "value": "本人",
            },
        )
        self.assertEqual(r.status_code, 200, r.json)

        doc_03 = self.wb.meeting_file(self.owner, mid, "summary")["content"]
        self.assertIn("数值：3批次", doc_03)
        self.assertIn("肯定与否定：不采用旧接口", doc_03)
        self.assertIn("协助：研发乙组", doc_03)
        self.assertNotIn("本人", doc_03)

        self._configure_vault(
            enabled=True,
            outputs=["minutes", "personal"],
            ack_local_visibility=True,
        )
        exported = self.wb.obsidian.export(
            self.owner,
            mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes", "personal"]},
        )["items"]
        by_kind = {item["kind"]: (self.vault / item["path"]).read_text() for item in exported}
        self.assertIn("数值：3批次", by_kind["minutes"])
        self.assertIn("肯定与否定：不采用旧接口", by_kind["minutes"])
        self.assertIn("协助：研发乙组", by_kind["minutes"])
        self.assertNotIn("本人", by_kind["minutes"])
        self.assertIn("数值：3批次", by_kind["personal"])
        self.assertIn("肯定与否定：不采用旧接口", by_kind["personal"])
        self.assertIn("牵头：本人", by_kind["personal"])

    def test_issue_11_per_fact_basis_stale_speaker_gating_filters_and_cursor_409(self):
        mid = self.wb.create(
            self.owner, NewMeeting(title="单事实过期与游标核验", data_scope="synthetic")
        )["id"]
        # 52 segments -> 52 action facts (>50 page size) so pagination produces next_cursor.
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(text="甲模块周报我来跟进，周三提交。", segment_id="s1"),
        )
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(text="甲模块周报或者周五提交，由测试组配合。", segment_id="s2"),
        )
        for idx in range(3, 55):
            self.wb.utterance(
                self.owner,
                mid,
                Utterance(
                    text=f"乙模块第{idx}项巡检任务下周完成。",
                    segment_id=f"s{idx}",
                ),
            )
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)

        def model(system, data, contract, validate, **kw):
            if contract is ScanPage:
                spans = data["segments"]
                claims = []
                for sp in spans:
                    sid = sp["span"]
                    q = {"span": sid, "quote": sp["text"]}
                    if sid == 1:
                        q2 = {"span": 2, "quote": spans[1]["text"]}
                        claims.append(
                            {
                                "kind": "action",
                                "text": "甲模块周报",
                                "state": "assigned",
                                "topic": "甲模块",
                                "refs": [q],
                                "fields": [
                                    {"field": "deliverable", "value": "甲模块周报", "refs": [q]},
                                    {"field": "due", "value": "周三", "refs": [q]},
                                    {"field": "due", "value": "周五", "refs": [q2]},
                                ],
                            }
                        )
                    elif sid >= 3:
                        claims.append(
                            {
                                "kind": "action",
                                "text": f"乙模块第{sid}项巡检任务",
                                "state": "assigned",
                                "topic": f"乙模块{sid}",
                                "refs": [q],
                                "fields": [
                                    {"field": "deliverable", "value": f"乙模块第{sid}项巡检任务", "refs": [q]},
                                ],
                            }
                        )
                return validate(
                    contract.model_validate(
                        {"coverage": [sp["span"] for sp in spans], "claims": claims}
                    )
                )
            verdicts = []
            for cand in data["candidates"]:
                cid = cand["candidate"]
                ev = [{"span": r["span"], "quote": r["quote"]} for r in cand["refs"]]
                if cand["text"] == "甲模块周报":
                    verdicts.append(
                        {
                            "candidate": cid,
                            "disposition": "retain",
                            "supported_text": "甲模块周报",
                            "supported_fields": ["deliverable", "due"],
                            "verified_state": "assigned",
                            "evidence": ev,
                            "emphasis": True,
                        }
                    )
                else:
                    verdicts.append(
                        {
                            "candidate": cid,
                            "disposition": "retain",
                            "supported_text": cand["text"],
                            "supported_fields": ["deliverable"],
                            "verified_state": "assigned",
                            "evidence": ev,
                            "emphasis": False,
                        }
                    )
            return validate(contract.model_validate({"verdicts": verdicts}))

        self.wb.finish_summary(self.agent, work, generate(model, work))

        first_page = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all",
            headers=self.h,
        ).json
        self.assertEqual(first_page["total"], 53)
        self.assertIsNotNone(first_page["next_cursor"])
        old_section_cursor = first_page["next_cursor"]
        old_digest = first_page["basis_digest"]
        self.assertTrue(old_digest)

        search_page = self.client.get(
            f"/live/v2/meetings/{mid}/minutes/search?q=模块", headers=self.h
        ).json
        self.assertEqual(search_page["total"], 53)
        self.assertIsNotNone(search_page["next_cursor"])
        old_search_cursor = search_page["next_cursor"]

        f_alpha = next(x for x in first_page["items"] if x["text"] == "甲模块周报")
        f_beta = next(x for x in first_page["items"] if x["text"] == "乙模块第3项巡检任务")

        # Confirm speaker="本人" on s1 (triggers self-acceptance) + keep_variants on f_alpha, and lead="本人" on f_beta.
        rev = first_page["revision"]
        for idx, ev in enumerate(
            (
                {
                    "key": "spk-s1",
                    "action": "confirm",
                    "fact_id": f_alpha["id"],
                    "field": "speaker",
                    "source_index": 0,
                    "value": "本人",
                },
                {
                    "key": "keep-due",
                    "action": "keep_variants",
                    "fact_id": f_alpha["id"],
                    "field": "due",
                },
                {
                    "key": "lead-s3",
                    "action": "confirm",
                    "fact_id": f_beta["id"],
                    "field": "lead",
                    "value": "本人",
                },
            )
        ):
            res = self.client.post(
                f"/live/v2/meetings/{mid}/minutes/events",
                headers=self.h,
                json={"expected_revision": rev + idx, **ev},
            )
            self.assertEqual(res.status_code, 200, res.json)

        mine_before = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=mine",
            headers=self.h,
        ).json
        self.assertEqual(
            {x["id"] for x in mine_before["items"]},
            {f_alpha["id"], f_beta["id"]},
        )

        # Grab fresh cursors at current revision before editing transcript.
        cur_sec_cursor = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all",
            headers=self.h,
        ).json["next_cursor"]
        cur_srch_cursor = self.client.get(
            f"/live/v2/meetings/{mid}/minutes/search?q=模块",
            headers=self.h,
        ).json["next_cursor"]

        # Step A: Edit ONLY segment s2 (which is referenced solely inside f_alpha.variants["due"] after keep_variants,
        # while primary source_refs[0] s1 is still at revision=1) -> f_alpha MUST immediately become basis_stale!
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(
                text="甲模块周报不再采用周五备选时间。",
                segment_id="s2",
                revision=2,
            ),
        )
        for bad_url in (
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all&cursor={cur_sec_cursor}",
            f"/live/v2/meetings/{mid}/minutes/search?q=模块&cursor={cur_srch_cursor}",
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all&cursor={old_section_cursor}",
            f"/live/v2/meetings/{mid}/minutes/search?q=模块&cursor={old_search_cursor}",
        ):
            self.assertEqual(
                self.client.get(bad_url, headers=self.h).status_code, 409, bad_url
            )
        mine_after_s2 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=mine",
            headers=self.h,
        ).json
        self.assertEqual([x["id"] for x in mine_after_s2["items"]], [f_beta["id"]])
        all_after_s2 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all",
            headers=self.h,
        ).json
        alpha_after_s2 = next(x for x in all_after_s2["items"] if x["id"] == f_alpha["id"])
        self.assertTrue(alpha_after_s2["basis_stale"])

        # Step B: Now also edit primary segment s1 -> stale speaker edit & self-acceptance on s1 must be gated too!
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(
                text="甲模块周报改由他人负责，待重新确认。",
                segment_id="s1",
                revision=2,
            ),
        )

        # filter=mine and /personal-brief immediately mask stale f_alpha while keeping current f_beta!
        mine_after = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=mine",
            headers=self.h,
        ).json
        self.assertNotEqual(mine_after["basis_digest"], old_digest)
        self.assertEqual([x["id"] for x in mine_after["items"]], [f_beta["id"]])
        self.assertFalse(mine_after["items"][0]["basis_stale"])

        brief_after = self.client.get(
            f"/live/v2/meetings/{mid}/personal-brief", headers=self.h
        ).json
        self.assertEqual(
            [x["id"] for x in brief_after["sections"]["personal"]], [f_beta["id"]]
        )

        # Stale speaker edit & self-acceptance on f_alpha must not remain projected, while filter=all & history retain f_alpha.
        all_after = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=all",
            headers=self.h,
        ).json
        alpha_after = next(x for x in all_after["items"] if x["id"] == f_alpha["id"])
        self.assertTrue(alpha_after["basis_stale"])
        self.assertNotIn("confirmed_speaker", alpha_after["source_refs"][0])
        self.assertNotIn("accepted", alpha_after["roles"])

        hist_after = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions&filter=history",
            headers=self.h,
        ).json
        self.assertIn(f_alpha["id"], {x["id"] for x in hist_after["items"]})

        # Also verify variant-only staleness: if s2 (only in f_alpha.variants["due"]) changes on a fresh run, f_alpha also marks basis_stale.
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{mid}/minutes?section=actions&filter=pending_review",
                headers=self.h,
            ).json["total"],
            51,
        )

    def test_issue_12_dynamic_baseline_field_revisions_carry_compatible_and_undo(self):
        mid = self.wb.create(
            self.owner, NewMeeting(title="修订溯源核验会", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(text="提交巡检方案，初步定在周三。", segment_id="s1"),
        )
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(text="补充一下，提交巡检方案也可以在周五。", segment_id="s2"),
        )
        self.wb.control(self.owner, mid, "end")

        def run_generation():
            w = self.wb.summary_work(self.agent)
            self.assertIsNotNone(w)

            def model(system, data, contract, validate, **kw):
                q1 = {"span": 1, "quote": "提交巡检方案，初步定在周三。"}
                q2 = {"span": 2, "quote": "补充一下，提交巡检方案也可以在周五。"}
                if contract is ScanPage:
                    return validate(
                        contract.model_validate(
                            {
                                "coverage": [1, 2],
                                "claims": [
                                    {
                                        "kind": "action",
                                        "text": "提交巡检方案",
                                        "state": "assigned",
                                        "topic": "巡检",
                                        "refs": [q1],
                                        "fields": [
                                            {"field": "deliverable", "value": "提交巡检方案", "refs": [q1]},
                                            {"field": "due", "value": "周三", "refs": [q1]},
                                            {"field": "due", "value": "周五", "refs": [q2]},
                                        ],
                                    }
                                ],
                            }
                        )
                    )
                return validate(
                    contract.model_validate(
                        {
                            "verdicts": [
                                {
                                    "candidate": 1,
                                    "disposition": "retain",
                                    "supported_text": "提交巡检方案",
                                    "supported_fields": ["deliverable", "due"],
                                    "verified_state": "assigned",
                                    "evidence": [q1],
                                    "emphasis": True,
                                }
                            ]
                        }
                    )
                )

            self.wb.finish_summary(self.agent, w, generate(model, w))

        run_generation()
        p0 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        fid = p0["items"][0]["id"]
        rev = p0["revision"]

        # 1. choose_variant picks "周五" (index 1) -> grounded in transcript, so no field_revisions yet.
        r1 = self.client.post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=self.h,
            json={
                "key": "pick-fri",
                "action": "choose_variant",
                "expected_revision": rev,
                "fact_id": fid,
                "field": "due",
                "variant_index": 1,
            },
        )
        self.assertEqual(r1.status_code, 200, r1.json)
        p1 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual(p1["items"][0]["fields"]["due"], "周五")
        self.assertNotIn("field_revisions", p1["items"][0])

        # 2. Owner manually confirms due="下周一", status="done", text="提交双人巡检终稿".
        for idx, ev in enumerate(
            (
                {"key": "rev-due", "action": "confirm", "fact_id": fid, "field": "due", "value": "下周一"},
                {"key": "rev-status", "action": "confirm", "fact_id": fid, "field": "status", "value": "done"},
                {"key": "rev-text", "action": "confirm", "fact_id": fid, "field": "text", "value": "提交双人巡检终稿"},
            )
        ):
            resp = self.client.post(
                f"/live/v2/meetings/{mid}/minutes/events",
                headers=self.h,
                json={"expected_revision": p1["revision"] + idx, **ev},
            )
            self.assertEqual(resp.status_code, 200, resp.json)

        p2 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        item2 = p2["items"][0]
        revs = item2["field_revisions"]
        self.assertEqual(revs["due"]["original_value"], "周五")
        self.assertEqual(revs["due"]["revised_value"], "下周一")
        self.assertEqual(revs["due"]["source_label"], "会后修订")
        self.assertTrue(revs["due"]["original_source_refs"])
        self.assertEqual(item2["field_sources"]["due"][0]["quote"], "补充一下，提交巡检方案也可以在周五。")
        self.assertEqual(revs["status"]["original_value"], "assigned")
        self.assertEqual(revs["status"]["revised_value"], "done")
        self.assertEqual(revs["text"]["original_value"], "提交巡检方案")
        self.assertEqual(revs["text"]["revised_value"], "提交双人巡检终稿")
        self.assertIn("含会后修订", item2["display_text"])

        doc_03 = self.wb.meeting_file(self.owner, mid, "summary")["content"]
        self.assertIn("表述来源：会后修订（原表述：提交巡检方案）", doc_03)
        self.assertIn("状态：已完成（原值：已指派；来源：会后修订）", doc_03)
        self.assertIn("期限：下周一（原值：周五；来源：会后修订）", doc_03)

        self._configure_vault(
            enabled=True, outputs=["minutes"], ack_local_visibility=True
        )
        obs_item = self.wb.obsidian.export(
            self.owner,
            mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )["items"][0]
        obs_md = (self.vault / obs_item["path"]).read_text()
        self.assertIn("表述来源：会后修订（原表述：提交巡检方案）", obs_md)
        self.assertIn("状态：已完成（原值：已指派；来源：会后修订）", obs_md)
        self.assertIn("期限：下周一（原值：周五；来源：会后修订）", obs_md)

        # 3. Regenerate V2 minutes -> carry_compatible preserves prior_grounded_value ("周五", "assigned", "提交巡检方案").
        self.wb.retry_summary(self.owner, mid, regenerate=True, v2=True)
        run_generation()
        p3 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        item3 = p3["items"][0]
        self.assertEqual(item3["field_revisions"]["due"]["original_value"], "周五")
        self.assertEqual(item3["field_revisions"]["status"]["original_value"], "assigned")
        self.assertEqual(item3["field_revisions"]["text"]["original_value"], "提交巡检方案")

        # 3b. Verify undo on run 3 (where choose_variant was carried) restores grounded "周五".
        confirm_events = [
            e["id"]
            for e in item3["revisions"]
            if e["field"] in ("due", "status", "text")
        ][-3:]
        cur_rev = p3["revision"]
        for idx, target_id in enumerate(confirm_events):
            u = self.client.post(
                f"/live/v2/meetings/{mid}/minutes/events",
                headers=self.h,
                json={
                    "key": f"undo-{idx}",
                    "action": "undo",
                    "expected_revision": cur_rev + idx,
                    "target_event": target_id,
                },
            )
            self.assertEqual(u.status_code, 200, u.json)
        p4 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        item4 = p4["items"][0]
        self.assertNotIn("field_revisions", item4)
        self.assertEqual(item4["fields"]["due"], "周五")
        self.assertEqual(item4["status"], "assigned")
        self.assertEqual(item4["text"], "提交巡检方案")
        self.assertNotIn("含会后修订", item4.get("display_text", ""))

        # 5. Re-confirm due="下周一" (after prior choose_variant="周五"), then regenerate where the model resolves/drops
        # 'due' variants -> carry_compatible MUST update g_old BEFORE skipping variant carry so prior_grounded_value="周五" (not None!).
        reconfirm = self.client.post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=self.h,
            json={
                "key": "rev-due-before-variant-drop",
                "action": "confirm",
                "expected_revision": p4["revision"],
                "fact_id": fid,
                "field": "due",
                "value": "下周一",
            },
        )
        self.assertEqual(reconfirm.status_code, 200, reconfirm.json)

        def run_generation_resolved_variants():
            w = self.wb.summary_work(self.agent)
            self.assertIsNotNone(w)

            def model_single_due(system, data, contract, validate, **kw):
                q1 = {"span": 1, "quote": "提交巡检方案，初步定在周三。"}
                if contract is ScanPage:
                    return validate(
                        contract.model_validate(
                            {
                                "coverage": [1, 2],
                                "claims": [
                                    {
                                        "kind": "action",
                                        "text": "提交巡检方案",
                                        "state": "assigned",
                                        "topic": "巡检",
                                        "refs": [q1],
                                        "fields": [
                                            {"field": "deliverable", "value": "提交巡检方案", "refs": [q1]},
                                            {"field": "due", "value": "周三", "refs": [q1]},
                                        ],
                                    }
                                ],
                            }
                        )
                    )
                return validate(
                    contract.model_validate(
                        {
                            "verdicts": [
                                {
                                    "candidate": 1,
                                    "disposition": "retain",
                                    "supported_text": "提交巡检方案",
                                    "supported_fields": ["deliverable", "due"],
                                    "verified_state": "assigned",
                                    "evidence": [q1],
                                    "emphasis": True,
                                }
                            ]
                        }
                    )
                )

            self.wb.finish_summary(self.agent, w, generate(model_single_due, w))

        self.wb.retry_summary(self.owner, mid, regenerate=True, v2=True)
        run_generation_resolved_variants()
        p5 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        item5 = p5["items"][0]
        self.assertEqual(item5["fields"]["due"], "下周一")
        self.assertEqual(item5["field_revisions"]["due"]["original_value"], "周五")

    def test_draft_export_is_manual_private_inert_and_bound_to_preview(self):
        mid = self.wb.create(self.owner, NewMeeting(title="合成评审", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="待确认", segment_id="s1"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)
        self._configure_vault(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        raw = "## 后续工作\n- [ ] 待确认\n![[嵌入]]\n![外部](https://example.invalid/img)\n<img src=x>"
        self.assertIsNone(self.wb.finish_summary(self.agent, work, {"draft": raw}))
        base = f"/live/v2/meetings/{mid}"
        req = {"vault_id": self.vid, "mode": "preview", "kinds": ["minutes"], "draft_revision": 1}
        preview = self.client.post(base + "/exports", headers=self.h, json=req)
        self.assertEqual(200, preview.status_code, preview.json)
        content = preview.json["items"][0]["content"]
        self.assertIn("未经逐条核对", content)
        for marker in ("- [ ]", "![[", "![", "<img"):
            self.assertNotIn(marker, content)
        publish = {**req, "mode": "publish", "receipt": preview.json["receipt"]}
        self.assertEqual(200, self.client.put(base + "/minutes/draft", headers=self.h,
                         json={"revision": 1, "markdown": "修订后的合成结论"}).status_code)
        self.assertEqual(409, self.client.post(base + "/exports", headers=self.h, json=publish).status_code)
        req["draft_revision"] = 2
        fresh = self.client.post(base + "/exports", headers=self.h, json=req).json
        actual = self.client.post(base + "/exports", headers=self.h,
                                  json={**req, "mode": "publish", "receipt": fresh["receipt"]})
        self.assertEqual(200, actual.status_code, actual.json)
        self.assertEqual(fresh["items"][0]["content"], (self.vault / actual.json["items"][0]["path"]).read_text())
        # Manual export of edited/stale draft remains allowed even on cloud-synced (shared=True) vaults.
        with self.wb.store.transaction() as db:
            db.execute("UPDATE wb_minutes_draft SET input='older' WHERE mid=?", (mid,))
        stale_same_rev = self.client.post(base + "/exports", headers=self.h, json=req)
        self.assertEqual(200, stale_same_rev.status_code, stale_same_rev.json)
        self.assertEqual("unchanged", stale_same_rev.json["items"][0]["state"])

        # Re-saving manual draft and bumping to rev=3, then staling transcript again -> preview succeeds on shared=True vault too.
        self.assertEqual(200, self.client.put(base + "/minutes/draft", headers=self.h,
                         json={"revision": 2, "markdown": "二次修订后的合成结论"}).status_code)
        with self.wb.store.transaction() as db:
            db.execute("UPDATE wb_minutes_draft SET input='older-2' WHERE mid=?", (mid,))
        req3 = {**req, "draft_revision": 3}
        self._configure_vault(shared=True, ack_local_visibility=True)
        shared_prev = self.client.post(base + "/exports", headers=self.h, json=req3)
        self.assertEqual(200, shared_prev.status_code, shared_prev.json)
        self.assertIn("本机修订稿", shared_prev.json["items"][0]["content"])
        self.assertIn("转写或查证依据在生成后有更新", shared_prev.json["items"][0]["content"])
        self._configure_vault(shared=False, ack_local_visibility=True)

        # A later review writes its own series, leaving the manual page alone;
        # if transcript later drifts (basis_stale=True), manual structured export still works without minting stale checkboxes, while automatic sync stays fenced.
        self.wb.retry_summary(self.owner, mid, regenerate=True, v2=True)
        review = self.wb.summary_work(self.agent)
        def one_action(system, data, contract, validate, **kw):
            if contract is ScanPage:
                return validate(contract.model_validate({
                    "coverage": [1],
                    "claims": [{"kind": "action", "text": "完成合成校验", "status": "assigned",
                                "roles": {"assigned": "李工"}, "sources": [{"span": 1, "quote": "待确认"}]}],
                }))
            return validate(contract.model_validate({"coverage": [1], "claims": data.get("claims", [])}))

        self.wb.finish_summary(self.agent, review, generate(one_action, review))
        verified = self.wb.obsidian.export(
            self.owner, mid, {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )["items"][0]
        original = self.vault / actual.json["items"][0]["path"]
        self.assertNotEqual(original, self.vault / verified["path"])
        self.assertEqual(fresh["items"][0]["content"], original.read_text())
        self.assertNotIn("修订后的合成结论", (self.vault / verified["path"]).read_text())

        # Mutate transcript after verified run -> basis_stale=True; manual export succeeds without new checkbox anchors, automatic fails closed.
        self._configure_vault(auto=True, outputs=["minutes", "personal"], ack_local_visibility=True)
        mid2 = self.wb.create(self.owner, NewMeeting(title="陈旧结构化手动导出", data_scope="synthetic"))["id"]
        quote2 = "请李工整理合成台账。"
        self.wb.utterance(self.owner, mid2, Utterance(text=quote2, segment_id="s1"))
        self.wb.utterance(self.owner, mid2, Utterance(text="补充一条无关背景。", segment_id="s2"))
        self.wb.control(self.owner, mid2, "end")
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "初稿"})
        self.wb.retry_summary(self.owner, mid2, regenerate=True, v2=True)
        w2 = self.wb.summary_work(self.agent)

        def action_mid2(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": quote2}
            if contract is ScanPage:
                return validate(contract.model_validate({
                    "coverage": [1, 2],
                    "claims": [{
                        "kind": "action",
                        "text": "整理合成台账",
                        "state": "assigned",
                        "topic": "台账",
                        "refs": [src],
                        "fields": [{"field": "assigned", "value": "李工", "refs": [src]}],
                    }],
                }))
            return validate(contract.model_validate({
                "verdicts": [{
                    "candidate": 1,
                    "disposition": "retain",
                    "supported_text": "整理合成台账",
                    "supported_fields": ["assigned"],
                    "verified_state": "assigned",
                    "evidence": [src],
                    "emphasis": True,
                }],
            }))

        self.wb.finish_summary(self.agent, w2, generate(action_mid2, w2))
        # Mutate s2 WITHOUT modifying s1: projection becomes basis_stale=True while A1.basis_stale stays False.
        self.wb.utterance(self.owner, mid2, Utterance(text="补充：刚才那项台账先暂停。", segment_id="s2", revision=2))
        stale_note = self.client.get(
            f"/live/v2/meetings/{mid2}/minutes?section=actions", headers=self.h
        ).json
        self.assertTrue(stale_note["basis_stale"])
        self.assertFalse(stale_note["items"][0]["basis_stale"])
        self.assertEqual([{"state": "blocked", "vault_id": self.vid}], self.wb.obsidian.after_minutes(self.owner, mid2))
        for export_kinds in (["minutes"], ["personal"]):
            stale_prev = self.client.post(
                f"/live/v2/meetings/{mid2}/exports",
                headers=self.h,
                json={"vault_id": self.vid, "mode": "preview", "kinds": export_kinds},
            )
            self.assertEqual(200, stale_prev.status_code, stale_prev.json)
            stale_md = stale_prev.json["items"][0]["content"]
            self.assertIn("转写或查证依据在生成后有更新", stale_md)
            self.assertIn("整理合成台账", stale_md)
            self.assertNotIn("- [ ]", stale_md)
            stale_pub = self.client.post(
                f"/live/v2/meetings/{mid2}/exports",
                headers=self.h,
                json={"vault_id": self.vid, "mode": "publish", "kinds": export_kinds, "receipt": stale_prev.json["receipt"]},
            )
            self.assertEqual(200, stale_pub.status_code, stale_pub.json)
        # Also mutate s1 directly and confirm manual export remains free of newly minted checkboxes.
        self.wb.utterance(self.owner, mid2, Utterance(text="请李工整理合成台账（补充说明）。", segment_id="s1", revision=2))
        stale_struct_prev = self.client.post(
            f"/live/v2/meetings/{mid2}/exports",
            headers=self.h,
            json={"vault_id": self.vid, "mode": "preview", "kinds": ["minutes"]},
        )
        self.assertEqual(200, stale_struct_prev.status_code, stale_struct_prev.json)
        self.assertNotIn("- [ ]", stale_struct_prev.json["items"][0]["content"])

    def test_issue_13_plain_then_checkbox_then_revision_task_anchor_lifecycle(self):
        mid = self.wb.create(
            self.owner, NewMeeting(title="复选框锚点生命周期", data_scope="synthetic")
        )["id"]
        quote = "周五前完成归档脚本自检。"
        self.wb.utterance(self.owner, mid, Utterance(text=quote, segment_id="s1"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)

        def model(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": quote}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "action",
                                    "text": "完成归档脚本自检",
                                    "state": "assigned",
                                    "topic": "自检",
                                    "refs": [src],
                                    "fields": [{"field": "due", "value": "周五", "refs": [src]}],
                                }
                            ],
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_text": "完成归档脚本自检",
                                "supported_fields": ["due"],
                                "verified_state": "assigned",
                                "evidence": [src],
                                "emphasis": True,
                            }
                        ]
                    }
                )
            )

        self.wb.finish_summary(self.agent, work, generate(model, work))

        # 1. First publish with tasks="plain" -> 0 checkboxes, 0 ^t- block anchors.
        self._configure_vault(
            enabled=True,
            outputs=["minutes"],
            template_layout={"tasks": "plain"},
            ack_local_visibility=True,
        )
        r1 = self.wb.obsidian.export(
            self.owner,
            mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )["items"][0]
        md1 = (self.vault / r1["path"]).read_text()
        self.assertEqual(md1.count("- [ ] "), 0)
        self.assertNotIn(" ^t-", md1)

        # 2. Switch to tasks="checkbox" and publish new revision -> 1 checkbox + ^t- anchor registered!
        self._configure_vault(template_layout={"tasks": "checkbox"})
        p_cur = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        fid = p_cur["items"][0]["id"]
        self.client.post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=self.h,
            json={
                "key": "due-r2",
                "action": "confirm",
                "expected_revision": p_cur["revision"],
                "fact_id": fid,
                "field": "due",
                "value": "周四",
            },
        )
        # Simulate external user note edit on r1 so r2 writes a distinct revision file, or template change writes r2.
        (self.vault / r1["path"]).write_text(md1 + "\n手写批注\n")
        r2 = self.wb.obsidian.export(
            self.owner,
            mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )["items"][0]
        md2 = (self.vault / r2["path"]).read_text()
        self.assertEqual(md2.count("- [ ] "), 1)
        self.assertIn(" ^t-", md2)

        # 3. Third revision -> 0 new checkboxes, references rev 2's block anchor ("首次任务位置").
        p_r2 = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h
        ).json
        self.client.post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=self.h,
            json={
                "key": "due-r3",
                "action": "confirm",
                "expected_revision": p_r2["revision"],
                "fact_id": fid,
                "field": "due",
                "value": "周三",
            },
        )
        (self.vault / r2["path"]).write_text(md2 + "\n第二次手写批注\n")
        r3 = self.wb.obsidian.export(
            self.owner,
            mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )["items"][0]
        md3 = (self.vault / r3["path"]).read_text()
        self.assertEqual(md3.count("- [ ] "), 0)
        self.assertIn("首次任务位置", md3)
        self.assertIn(r2["path"].removesuffix(".md") + "#^t-", md3)


class LegacyPlainTaskTests(unittest.TestCase):
    def _fixture(self, *, stale_links=False, legacy_plain=True, tasks=None, earlier_page=False):
        from live.obsidian_files import fingerprint
        from live.obsidian_query import body_lines
        from live.obsidian_suppression import line_hashes
        from live.obsidian_vault import ART
        from tests.test_obsidian_vault import SyntheticVaultServiceTests

        case = SyntheticVaultServiceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.configure(enabled=True, outputs=["minutes", "personal"], ack_local_visibility=True)
        if tasks is not None:
            case.tasks = tasks
        if earlier_page:
            saved, case.tasks = case.tasks, []
            with patch("live.obsidian_vault.timestamp", return_value="2025-12-26T00:00:00+00:00"):
                case.publish(kinds=["personal"])
            case.tasks = saved
            case.rev += 1
        first = case.publish(kinds=["minutes"])[0]
        original = case.vault / first["path"]
        case.title += " · 修订版"
        case.rev += 1
        if stale_links:
            # Earlier releases linked both later outputs to the same plain block.
            case.publish()
        if legacy_plain:
            # 840cecf emitted "- text ^t-id" and reserved its block even in plain layout.
            raw = original.read_bytes().replace(b"- [ ] ", b"- ")
            original.write_bytes(raw)
            with case.store.transaction() as db:
                record = case.store._get(db, ART, first["id"])
                record.update(
                    hash=fingerprint(raw),
                    line_hashes=sorted({h for _, line in body_lines(raw) for h in line_hashes(line)}),
                )
                case.store._put(db, ART, first["id"], record)
        return case, original

    def test_legacy_plain_republishes_once_even_with_existing_same_revision_links(self):
        for stale_links in (False, True):
            with self.subTest(stale_links=stale_links):
                case, original = self._fixture(stale_links=stale_links)
                original.write_text(original.read_text() + "\n保留手写批注\n")
                before = {p: p.read_bytes() for p in case.vault.rglob("*.md")}
                params = {"vault_id": case.vid, "kinds": ["minutes", "personal"]}
                preview = case.service.export_request(case.owner, case.mid, {**params, "mode": "preview"})
                self.assertEqual(preview["items"][0].get("content", "").count("- [ ] "), 1)
                self.assertEqual(before, {p: p.read_bytes() for p in case.vault.rglob("*.md")})
                minted, linked = case.service.export_request(
                    case.owner, case.mid, {**params, "mode": "publish", "receipt": preview["receipt"]}
                )["items"]
                self.assertEqual((case.vault / minted["path"]).read_text().count("- [ ] "), 1)
                self.assertIn(minted["path"].removesuffix(".md") + "#^t-", (case.vault / linked["path"]).read_text())
                self.assertEqual([x["state"] for x in case.publish()], ["unchanged", "unchanged"])
                self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
                self.assertEqual(sum(p.read_text().count("- [ ] ") for p in case.vault.rglob("*.md")), 1)

    def test_never_recreates_user_removed_or_ambiguous_task(self):
        for mode in ("removed-checkbox", "completed", "edited", "duplicate", "missing", "converted", "extra-box", "fenced"):
            with self.subTest(mode=mode):
                case, original = self._fixture(legacy_plain=mode != "removed-checkbox")
                page = original.read_text()
                line = next(x for x in page.splitlines() if " ^t-" in x)
                changed = {
                    "removed-checkbox": line.replace("- [ ] ", "- "),
                    "completed": line.replace("- ", "- [x] ", 1),
                    "edited": line.replace("- ", "- 已调整 ", 1),
                    "duplicate": line + "\n" + line,
                    "missing": "",
                    "converted": "正文 " + line[2:],
                    "extra-box": line + "\n- [x] " + line[2:].split(" ^t-", 1)[0],
                    "fenced": "~~~\n" + line + "\n~~~",
                }[mode]
                original.write_text(page.replace(line, changed))
                before = original.read_bytes()
                written = case.publish(kinds=["minutes"])[0]
                note = (case.vault / written["path"]).read_text()
                self.assertNotIn("- [ ] ", note)
                self.assertIn("首次任务位置" if mode == "completed" else "请重新绑定", note)
                self.assertEqual(original.read_bytes(), before)

    def _assert_rebind(self, case):
        before = {p: p.read_bytes() for p in case.vault.rglob("*.md")}
        preview = case.publish(mode="preview", kinds=["minutes"])[0]
        self.assertIn("请重新绑定", preview["content"])
        result = case.publish(kinds=["minutes"])[0]
        body = (case.vault / result["path"]).read_text()
        self.assertIn("请重新绑定", body)
        self.assertNotIn("#^t-", body)
        self.assertNotIn("- [ ] ", body)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        self.assertEqual(case.publish(kinds=["minutes"])[0]["state"], "unchanged")

    def test_legacy_plain_is_not_a_task_link_or_code_example(self):
        for mode in ("indented", "fenced", "comment", "html-comment", "parent"):
            with self.subTest(mode=mode):
                case, original = self._fixture()
                page = original.read_text()
                line = next(x for x in page.splitlines() if " ^t-" in x)
                if mode == "parent":
                    case.tasks = [{"id": "after", "text": "复核", "task_anchor_fid": "T1"}]
                else:
                    replacement = {
                        "indented": "    " + line,
                        "fenced": "~~~~\n~~~\n" + line + "\n~~~\n~~~~",
                        "comment": "%%\n" + line + "\n%%",
                        "html-comment": "<!-- 暂存示例\n" + line + "\n-->",
                    }[mode]
                    original.write_text(page.replace(line, replacement))
                self._assert_rebind(case)

    def test_legacy_plain_respects_checked_tasks_on_subsequent_authorized_pages(self):
        from live.obsidian_vault import ART

        for kind, variant in (
            ("minutes", "keep-id"), ("personal", "keep-id"), ("personal", "unkeyed"),
            ("minutes", "link"), ("personal", "link"), ("minutes", "open-link"),
            ("personal", "dated-link"), ("minutes", "nested"), ("personal", "inline-comment"),
        ):
            with self.subTest(kind=kind, variant=variant):
                case, original = self._fixture(stale_links=True)
                with case.store.read_transaction(fenced=True) as db:
                    later = next(case.vault / a["path"] for a in case.store._all(db, ART)
                                 if a["kind"] == kind and case.vault / a["path"] != original)
                line = next(x for x in original.read_text().splitlines() if " ^t-" in x)
                checked = line.replace("- ", "- [x] ", 1)
                link = next(x for x in later.read_text().splitlines() if "首次任务位置" in x)
                converted = link.replace("- ", "- [x] ", 1)
                replacement = {
                    "keep-id": checked,
                    "unkeyed": checked.split(" ^t-", 1)[0],
                    "link": converted,
                    "open-link": link.replace("- ", "- [ ] ", 1),
                    "dated-link": converted + " ✅ 2026-12-26",
                    "nested": "- 本周待办\n    " + checked,
                    "inline-comment": checked.replace(" ^t-", " %% 已同步 %% ^t-"),
                }[variant]
                later.write_text(later.read_text().replace(link, replacement))
                self._assert_rebind(case)
                with case.store.read_transaction(fenced=True) as db:
                    owners = [case.vault / r["path"] for r in case.store._all(db, ART) if r.get("anchors")]
                self.assertEqual(owners, [original])

    def test_legacy_checks_user_edits_on_older_unrelated_revision(self):
        case, original = self._fixture(earlier_page=True)
        earlier = next(p for p in case.vault.rglob("*.md") if p != original)
        line = next(x for x in original.read_text().splitlines() if " ^t-" in x)
        earlier.write_text(earlier.read_text() + "\n" + line.replace("- ", "- [x] ", 1) + "\n")
        self._assert_rebind(case)

    def test_legacy_checks_unkeyed_tasks_against_both_labels(self):
        for pattern in ("> - [x] {}", "1. [x] {}", "- [x] {} ✅ 2026-12-26", "-  [x] {}", "- [x] 改后复查"):
            with self.subTest(pattern=pattern):
                case, original = self._fixture()
                page = original.read_text()
                label = next(x[2:].split(" ^t-", 1)[0] for x in page.splitlines() if " ^t-" in x)
                case.tasks = [{"id": "T1", "text": "改后复查"}]
                original.write_text(page + "\n" + pattern.format(label) + "\n")
                self._assert_rebind(case)

    def test_legacy_preview_only_reads_authorized_pages_once(self):
        case, original = self._fixture(stale_links=True)
        with patch.object(case.service, "_file_state", wraps=case.service._file_state) as read:
            case.publish(mode="preview", kinds=["minutes"])
            pages = [call.args[1]["path"] for call in read.call_args_list]
            self.assertCountEqual(pages, [str(p.relative_to(case.vault)) for p in case.vault.rglob("*.md")])
            read.reset_mock()
            case.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
            case.publish(mode="preview", kinds=["minutes"])
            self.assertEqual([call.args[1]["kind"] for call in read.call_args_list], ["minutes", "minutes"])
        case.publish(kinds=["minutes"])
        with patch.object(case.service, "_file_state", wraps=case.service._file_state) as read:
            case.publish(mode="preview", kinds=["minutes"])
            self.assertEqual(read.call_count, 1)
            self.assertNotEqual(case.vault / read.call_args.args[1]["path"], original)

    def test_legacy_rechecks_link_page_edited_during_publish(self):
        from live.obsidian_files import VaultFS
        from live.obsidian_vault import ART
        from live.store import LiveError

        case, original = self._fixture(stale_links=True)
        with case.store.read_transaction(fenced=True) as db:
            page = next(case.vault / a["path"] for a in case.store._all(db, ART) if a["kind"] == "personal")
        line = next(x for x in original.read_text().splitlines() if " ^t-" in x)
        checked = line.replace("- ", "- [x] ", 1)
        saved = page.read_text()
        before = set(case.vault.rglob("*.md"))
        fill_stage = VaultFS.fill_stage

        def edit_link_page(fs, *args, **kwargs):
            fill_stage(fs, *args, **kwargs)
            page.write_text(saved + "\n" + checked + "\n")

        with patch.object(VaultFS, "fill_stage", edit_link_page), self.assertRaises(LiveError):
            case.publish(kinds=["minutes"])
        with self.assertRaises(LiveError):
            case.publish(kinds=["minutes"])
        self.assertEqual(set(case.vault.rglob("*.md")), before)
        self.assertIn(checked, page.read_text())

    def test_legacy_same_label_with_distinct_task_ids_keeps_checked_one(self):
        case, original = self._fixture(tasks=[{"id": fid, "text": "复查"} for fid in ("T1", "T2")])
        page = original.read_text()
        first, second = [x for x in page.splitlines() if " ^t-" in x]
        original.write_text(page.replace(first, first.replace("- ", "- [x] ", 1)))
        before = original.read_bytes()
        result = case.publish(kinds=["minutes"])[0]
        body = (case.vault / result["path"]).read_text()
        self.assertIn("#" + first.split(" ", 2)[-1], body)
        self.assertIn(second.replace("- ", "- [ ] ", 1), body)
        self.assertEqual(body.count("- [ ] "), 1)
        self.assertNotIn("请重新绑定", body)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(case.publish(kinds=["minutes"])[0]["state"], "unchanged")

    def test_rechecks_legacy_ownership_before_publish_and_on_resume(self):
        from live.store import LiveError
        from live.obsidian_files import VaultFS

        case, original = self._fixture()
        page = original.read_text()
        line = next(x for x in page.splitlines() if " ^t-" in x)
        checked = page.replace(line, line.replace("- ", "- [x] ", 1))
        params = {"vault_id": case.vid, "kinds": ["minutes"]}
        preview = case.service.export_request(case.owner, case.mid, {**params, "mode": "preview"})
        original.write_text(checked)
        with self.assertRaises(LiveError):
            case.service.export_request(
                case.owner, case.mid, {**params, "mode": "publish", "receipt": preview["receipt"]}
            )
        self.assertEqual(list(case.vault.rglob("*.md")), [original])
        original.write_text(page)
        fill_stage = VaultFS.fill_stage

        def edit_after_preview(fs, *args, **kwargs):
            fill_stage(fs, *args, **kwargs)
            original.write_text(checked)

        with patch.object(VaultFS, "fill_stage", edit_after_preview), self.assertRaises(LiveError):
            case.publish(kinds=["minutes"])
        self.assertEqual(list(case.vault.rglob("*.md")), [original])
        with self.assertRaises(LiveError):
            case.publish(kinds=["minutes"])
        self.assertEqual(original.read_text(), checked)
        original.write_text(page)
        with self.assertRaises(LiveError):
            case.publish(kinds=["personal"])
        self.assertEqual(case.publish(kinds=["minutes"])[0]["state"], "written")
        self.assertEqual(case.publish(kinds=["personal"])[0]["state"], "written")
        self.assertEqual(sum(p.read_text().count("- [ ] ") for p in case.vault.rglob("*.md")), 1)

    def test_legacy_transfer_receipt_loss_recovers_without_duplicate(self):
        case, original = self._fixture()
        before = original.read_bytes()
        put = case.store._put

        def lose(db, kind, key, value):
            if kind == "wb_obsidian_artifact" and value.get("state") == "written" and value.get("rev") == 2:
                raise RuntimeError("lost publication receipt")
            put(db, kind, key, value)

        with patch.object(case.store, "_put", side_effect=lose), self.assertRaisesRegex(RuntimeError, "lost publication"):
            case.publish(kinds=["minutes"])
        self.assertEqual(case.publish(kinds=["minutes"])[0]["state"], "written")
        self.assertEqual(case.publish(kinds=["minutes"])[0]["state"], "unchanged")
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(sum(p.read_text().count("- [ ] ") for p in case.vault.rglob("*.md")), 1)


if __name__ == "__main__":
    unittest.main()
