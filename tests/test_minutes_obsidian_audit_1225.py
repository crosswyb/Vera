"""Synthetic regression tests for 2026-12-25 audit fixes across Minutes v2, Search, Ask, and Obsidian."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from live.minutes_pipeline import ScanPage, generate
from live.minutes_service import original_hints, verified_cards
from live.obsidian_files import VaultFS
from live.obsidian_index import LocalIndex
from live.provider_settings import ModelService, SearchService, Services
from live.search_providers import source_url
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import WorkbenchRuntime
from tests.workbench_search_fixture import create_app


def _sample_v2_model(quote_text: str, *, include_decision: bool = False):
    def model(system, data, contract, validate, **kw):
        src = {"span": 1, "quote": quote_text}
        if contract is ScanPage:
            claims = [
                {
                    "kind": "action",
                    "text": "下周交方案",
                    "state": "assigned",
                    "topic": "方案",
                    "refs": [src],
                    "fields": [
                        {"field": "deliverable", "value": "交方案", "refs": [src]},
                        {"field": "due", "value": "下周", "refs": [src]},
                    ],
                }
            ]
            if include_decision:
                claims.append(
                    {
                        "kind": "decision",
                        "text": "统一采用双人复核机制",
                        "state": "stated",
                        "topic": "复核",
                        "refs": [src],
                        "fields": [],
                    }
                )
            return validate(contract.model_validate({"coverage": [1], "claims": claims}))
        verdicts = [
            {
                "candidate": 1,
                "disposition": "retain",
                "supported_text": "交方案",
                "supported_fields": ["deliverable", "due"],
                "verified_state": "assigned",
                "evidence": [src],
                "emphasis": True,
            }
        ]
        if include_decision:
            verdicts.append(
                {
                    "candidate": 2,
                    "disposition": "retain",
                    "supported_text": "统一采用双人复核机制",
                    "supported_fields": [],
                    "verified_state": "stated",
                    "evidence": [src],
                    "emphasis": True,
                }
            )
        return validate(contract.model_validate({"verdicts": verdicts}))

    return model


class MinutesAndSearchAudit1225Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.quote = "你牵头，下周交方案，统一采用双人复核机制。"
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                    "memory_learning_quality_trial": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.mid = self.wb.create(
            self.owner, NewMeeting(title="合成审计会", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner, self.mid, Utterance(text=self.quote, segment_id="s1")
        )
        self.wb.control(self.owner, self.mid, "end")
        self.client = self.app.test_client()
        self.base = "/live/v2/meetings/" + self.mid
        self.h = {"Authorization": "Bearer fixture-owner-0"}

    def _build_v2(self, *, include_decision=False):
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        result = generate(
            _sample_v2_model(self.quote, include_decision=include_decision), work
        )
        self.wb.finish_summary(self.agent, work, result)
        return work

    def test_p1_v1_stale_minutes_preserve_old_items_and_unmask_inflight_or_error_states(
        self,
    ):
        self._build_v2()
        initial = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertTrue(initial["complete"])
        self.assertFalse(initial["basis_stale"])
        fid = initial["items"][0]["id"]

        # Apply an owner confirmation before transcript drifts.
        edit_resp = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "confirm",
                "key": "owner-lead-1",
                "expected_revision": initial["revision"],
                "fact_id": fid,
                "field": "lead",
                "value": "本人",
            },
        )
        self.assertEqual(200, edit_resp.status_code, edit_resp.data)

        # Mutate transcript (revision=2 on existing segment s1) so basis becomes stale without clicking regenerate.
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(
                text="你牵头，下周交方案，并补充一条待核对的新原话。",
                segment_id="s1",
                revision=2,
            ),
        )

        stale_view = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual("stale", stale_view["state"])
        self.assertTrue(stale_view["basis_stale"])
        self.assertFalse(stale_view["complete"])
        self.assertEqual(1, stale_view["total"])
        self.assertEqual("交方案", stale_view["items"][0]["text"])
        self.assertEqual("本人", stale_view["items"][0]["roles"]["lead"])

        # Local search, personal brief, and /files/summary remain readable on old revision.
        search_view = self.client.get(
            self.base + "/minutes/search", headers=self.h, query_string={"q": "方案"}
        ).json
        self.assertTrue(search_view["basis_stale"])
        self.assertEqual(1, search_view["total"])

        brief_view = self.client.get(self.base + "/personal-brief", headers=self.h).json
        self.assertTrue(brief_view["basis_stale"])
        self.assertEqual(1, len(brief_view["sections"]["actions"]))

        summary_doc = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertTrue(summary_doc["basis_stale"])
        self.assertIn("上一版已核对纪要", summary_doc["content"])
        self.assertIn("交方案", summary_doc["content"])

        # New edits on stale snapshot are still rejected (409), and hints stay empty.
        stale_edit = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "confirm",
                "key": "owner-lead-2",
                "expected_revision": stale_view["revision"],
                "fact_id": fid,
                "field": "due",
                "value": "周五",
            },
        )
        self.assertEqual(409, stale_edit.status_code)
        with self.wb.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            self.assertEqual(
                {"topics": [], "decisions": [], "actions": [], "open_questions": []},
                original_hints(self.wb, db, m),
            )

        # Trigger regeneration: pending -> running -> outcome_unknown -> confirm_resend -> failed
        # None of these states may be masked by "stale", and old items remain visible throughout.
        run_resp = self.client.post(self.base + "/minutes/runs", headers=self.h, json={})
        self.assertEqual(202, run_resp.status_code)
        pending_view = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual("pending", pending_view["state"])
        self.assertTrue(pending_view["basis_stale"])
        self.assertEqual(1, pending_view["total"])

        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        running_view = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual("running", running_view["state"])
        self.assertTrue(running_view["basis_stale"])
        self.assertEqual(1, running_view["total"])

        self.wb.finish_summary(self.agent, work, None, error="outcome_unknown")
        unknown_view = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual("outcome_unknown", unknown_view["state"])
        self.assertTrue(unknown_view["basis_stale"])
        self.assertEqual(1, unknown_view["total"])
        self.assertEqual(
            409,
            self.client.post(
                self.base + "/minutes/runs", headers=self.h, json={}
            ).status_code,
        )
        resend = self.client.post(
            self.base + "/minutes/runs",
            headers=self.h,
            json={"confirm_resend": True},
        )
        self.assertEqual(202, resend.status_code)

        work2 = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work2, None, error="provider_failed")
        failed_view = self.client.get(
            self.base + "/minutes?section=actions", headers=self.h
        ).json
        self.assertEqual("failed", failed_view["state"])
        self.assertTrue(failed_view["basis_stale"])
        self.assertEqual("交方案", failed_view["items"][0]["text"])
        self.assertEqual("本人", failed_view["items"][0]["roles"]["lead"])

    def test_p1_v2_and_p2_09_learning_sources_anchors_and_deletion_fenced_exclude(self):
        self._build_v2(include_decision=True)
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            sources = self.wb.memory_learning_sources(db, m)
            self.assertGreaterEqual(len(sources["summary_hints"]), 1)
            for hint in sources["summary_hints"]:
                self.assertTrue(hint.get("anchor", "").startswith("minutes-"), hint)
            claimed = self.wb.business_memory._claim_summary(
                db,
                f"{m['project_id']}:{self.mid}",
                {"summary_cursor": 0, "recipient_id": "a" * 64},
                m,
                time.time(),
                sources,
            )
            self.assertIsNotNone(claimed)
            self.assertEqual("summary", claimed["hint_items"][0]["source"]["kind"])
            self.assertTrue(
                claimed["hint_items"][0]["source"]["anchor"].startswith("minutes-")
            )

        # P2-09: deleting / delete_failed must return 409 meeting_deletion_fenced, not 404.
        for fenced_state in ("deleting", "delete_failed"):
            with self.wb.store.transaction() as db:
                m = self.wb.store._get(db, "wb_meeting", self.mid)
                m["state"] = fenced_state
                self.wb._save(db, m)
            with self.assertRaises(LiveError) as ctx:
                self.wb.business_memory.exclude(self.owner, self.mid, True)
            self.assertEqual(409, ctx.exception.status)
            self.assertEqual(
                "meeting_deletion_fenced", ctx.exception.details.get("code")
            )

        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m["state"] = "expired"
            self.wb._save(db, m)
        with self.assertRaises(LiveError) as expired_ctx:
            self.wb.business_memory.exclude(self.owner, self.mid, True)
        self.assertEqual(404, expired_ctx.exception.status)

    def test_p1_v3_verified_cards_retain_https_query_urls_and_drop_unsafe_urls(self):
        seg = {
            "id": "s1",
            "revision": 1,
            "text": "按标准执行双人复核。",
            "audio_start_ms": 1000,
            "audio_end_ms": 2000,
            "capture_epoch": "e1",
        }
        good_q = {
            "id": "q-query",
            "project_id": "p",
            "meeting_id": "m",
            "title": "标准条款是什么？",
            "state": "completed",
            "version": 1,
            "generation": 1,
            "basis_stale": False,
            "evidence_need": "public",
            "detection_context": "meeting",
            "answer_context": "no_memory",
            "memory_used": False,
            "source_refs": [
                {
                    "segment_id": "s1",
                    "revision": 1,
                    "quote": "按标准执行双人复核。",
                }
            ],
            "result": {
                "evidence_status": "supported",
                "brief": {"short_answer": "标准要求全流程双人复核。"},
                "sources": [
                    {
                        "url": "https://std.example.org/gb/detail?id=71F772D8&hcno=123#clause-4",
                        "title": "公开标准详情页",
                        "retrieved_at": "2026-12-25T08:00:00Z",
                        "content_hash": "b" * 64,
                        "read_status": "read",
                    }
                ],
            },
        }
        bad_q = {
            **good_q,
            "id": "q-ssrf",
            "result": {
                **good_q["result"],
                "sources": [
                    {
                        "url": "https://[64:ff9b::127.0.0.1]/internal?id=1",
                        "title": "NAT64",
                        "retrieved_at": "2026-12-25T08:00:00Z",
                        "content_hash": "c" * 64,
                        "read_status": "read",
                    },
                    {
                        "url": "http://std.example.org/gb/detail?id=1",
                        "title": "Plain HTTP",
                        "retrieved_at": "2026-12-25T08:00:00Z",
                        "content_hash": "d" * 64,
                        "read_status": "read",
                    },
                ],
            },
        }

        class StubWB:
            def _items(self, *args):
                return [good_q, bad_q]

        cards = {
            row["text"]: row
            for row in verified_cards(
                StubWB(), None, {"project_id": "p", "id": "m"}, [seg]
            )
        }
        self.assertIn("标准要求全流程双人复核。", cards)
        retained = cards["标准要求全流程双人复核。"]
        self.assertEqual("stated", retained["status"])
        self.assertEqual(
            "https://std.example.org/gb/detail?id=71F772D8&hcno=123",
            retained["verified_sources"][0]["url"],
        )
        rejected = cards["标准条款是什么？"]
        self.assertEqual("disputed", rejected["status"])
        self.assertEqual([], rejected["verified_sources"])

    def test_p2_18_source_url_rejects_ipv6_nat64_and_embedded_non_global_ipv4(self):
        blocked = (
            "https://[64:ff9b::127.0.0.1]/",
            "https://[64:ff9b::169.254.169.254]/latest/meta-data",
            "https://[64:ff9b::10.0.0.1]/",
            "https://[64:ff9b::100.64.0.1]/",
            "https://[64:ff9b:1::10.0.0.1]/",
            "https://[64:ff9b:1::93.184.216.34]/",
            "https://[::ffff:127.0.0.1]/",
            "https://[::ffff:0:127.0.0.1]/",
            "https://[2002:7f00:0001::1]/",
            "https://[2002:6440:0001::1]/",
            "https://[fe80::1]/",
        )
        for bad in blocked:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                source_url(bad)

        allowed = (
            "https://[2606:4700:4700::1111]/dns-query?name=example.org",
            "https://[64:ff9b::93.184.216.34]/doc?id=42",
            "https://example.org/search?q=alpha&page=2",
        )
        for ok in allowed:
            with self.subTest(ok=ok):
                self.assertEqual(ok, source_url(ok))


class ObsidianAndStorageAudit1225Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = create_app(
            self.root / "state" / "workbench.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "archives" / "meetings",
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
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.service = self.wb.obsidian
        self.client = self.app.test_client()
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.native_h = {
            **self.h,
            "X-ZSJH-Speech-Token": "synthetic-native-token",
        }
        self.vault = self.root / "workspaces" / "TeamVault"
        self.vault.mkdir(parents=True)
        (self.vault / ".obsidian").mkdir()

        self.mid = self.wb.create(
            self.owner, NewMeeting(title="合成库审计", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(text="你牵头，下周交方案，统一采用双人复核机制。", segment_id="s1"),
        )
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(
            self.agent,
            work,
            generate(
                _sample_v2_model("你牵头，下周交方案，统一采用双人复核机制。"), work
            ),
        )

    def _select_vault(self, path: Path, **extra):
        return self.client.post(
            "/live/v2/vaults/native-select",
            headers=self.native_h,
            json={"path": str(path), **extra},
        )

    def test_p2_17_bidirectional_storage_vault_overlap_and_case_variants(self):
        sel = self._select_vault(self.vault)
        self.assertEqual(200, sel.status_code, sel.json)
        vid = sel.json["vault"]["id"]

        # Setting output_root inside the vault, equal to the vault, or enclosing the vault must fail (409).
        for bad_target in (
            self.vault,
            self.vault / "MeetingExports",
            self.vault.parent,
        ):
            with self.subTest(bad_target=str(bad_target)):
                resp = self.client.put(
                    "/live/v2/storage",
                    headers=self.h,
                    json={"output_root": str(bad_target)},
                )
                self.assertEqual(409, resp.status_code, resp.json)

        if sys.platform == "darwin":
            upper_vault = self.vault.parent / "TEAMVAULT"
            if upper_vault.exists():
                # Case-variant storage inside vault is also blocked.
                resp = self.client.put(
                    "/live/v2/storage",
                    headers=self.h,
                    json={"output_root": str(upper_vault / "SubDir")},
                )
                self.assertEqual(409, resp.status_code, resp.json)
                # Case-variant native-select returns the existing vault instead of a duplicate grant.
                again = self._select_vault(upper_vault)
                self.assertEqual(200, again.status_code, again.json)
                self.assertEqual(vid, again.json["vault"]["id"])
                self.assertEqual(1, len(self.service.list(self.owner)["vaults"]))

                # Case-variant match_folders ("vera") vs export folder ("Vera") after atomic save must not self-conflict.
                (self.vault / "Vera").mkdir(exist_ok=True)
                v_info = self.service.list(self.owner)["vaults"][0]
                self.service.configure(
                    self.owner,
                    vid,
                    {
                        "expected_epoch": v_info["epoch"],
                        "enabled": True,
                        "outputs": ["minutes"],
                        "folder": "Vera",
                        "match_folders": ["vera"],
                        "purposes": ["organize"],
                        "ack_local_visibility": True,
                    },
                )
                pub = self.service.export(
                    self.owner,
                    self.mid,
                    {
                        "vault_id": vid,
                        "mode": "publish",
                        "kinds": ["minutes"],
                    },
                )
                note_path = self.vault / pub["items"][0]["path"]
                edited_bytes = note_path.read_bytes() + "\n用户原子保存补充备注\n".encode()
                tmp_note = note_path.with_name(".atomic-save.md")
                tmp_note.write_bytes(edited_bytes)
                os.replace(tmp_note, note_path)
                prev_after = self.service.export(
                    self.owner,
                    self.mid,
                    {"vault_id": vid, "mode": "preview", "kinds": ["minutes"]},
                )
                self.assertTrue(prev_after["items"][0]["edited"])

        # A disjoint sibling directory succeeds.
        clean_out = self.root / "archives" / "separate_meetings"
        ok = self.client.put(
            "/live/v2/storage",
            headers=self.h,
            json={"output_root": str(clean_out)},
        )
        self.assertEqual(200, ok.status_code, ok.json)

    def test_p2_16_uuid_reconnect_verifies_exports_and_supports_mountpoint_drift(self):
        from live.obsidian_vault import ART, GRANT, scoped

        with patch("live.obsidian_files.volume_uuid", return_value="e" * 32):
            mount_a = self.root / "Volumes" / "DiskA" / "ProjectVault"
            mount_a.mkdir(parents=True)
            (mount_a / ".obsidian").mkdir()
            sel = self._select_vault(mount_a)
            self.assertEqual(200, sel.status_code, sel.json)
            vid = sel.json["vault"]["id"]
            self.service.configure(
                self.owner,
                vid,
                {
                    "expected_epoch": sel.json["vault"]["epoch"],
                    "enabled": True,
                    "outputs": ["minutes"],
                    "ack_local_visibility": True,
                },
            )
            written = self.service.export(
                self.owner,
                self.mid,
                {
                    "vault_id": vid,
                    "mode": "publish",
                    "kinds": ["minutes"],
                },
            )["items"]
            exported_file = mount_a / written[0]["path"]
            original_bytes = exported_file.read_bytes()

            # Simulate remount with a new st_dev while keeping 4-tuple volume_uuid.
            with self.wb.store.transaction() as db:
                grant = self.service.grant(db, self.owner, vid)
                self.assertEqual(4, len(grant["identity"]))
                grant["identity"][0] += 7
                self.wb.store._put(db, GRANT, vid, grant)
                for rec in scoped(db, ART, self.owner, vid):
                    rec["file_id"][0] += 7
                    self.wb.store._put(db, ART, rec["id"], rec)

            token = self._select_vault(mount_a).json["reconnect"]
            # Overwrite exported file in-place (same st_ino!) with unrelated content: MUST fail closed (409)!
            exported_file.write_text("tampered note without vera_id")
            denied = self._select_vault(mount_a, reconnect=token)
            self.assertEqual(409, denied.status_code, denied.json)

            # Restore authentic exported content and simulate mountpoint drift (/Volumes/DiskA -> /Volumes/DiskA 1).
            exported_file.write_bytes(original_bytes)
            mount_b = self.root / "Volumes" / "DiskA 1"
            mount_b.mkdir(parents=True)
            drifted_vault = mount_b / "ProjectVault"
            mount_a.rename(drifted_vault)

            drift_prompt = self._select_vault(drifted_vault)
            self.assertEqual(200, drift_prompt.status_code, drift_prompt.json)
            self.assertIn("reconnect", drift_prompt.json)
            confirmed = self._select_vault(
                drifted_vault, reconnect=drift_prompt.json["reconnect"]
            )
            self.assertEqual(200, confirmed.status_code, confirmed.json)
            self.assertEqual(vid, confirmed.json["vault"]["id"])

            prev_ok = self.service.export(
                self.owner,
                self.mid,
                {"vault_id": vid, "mode": "preview", "kinds": ["minutes"]},
            )
            self.assertEqual("unchanged", prev_ok["items"][0]["state"])

    def test_p2_19_and_p3_2_index_eviction_capacity_rollback_and_fenced_share_json(self):
        notes = self.vault / "Notes"
        notes.mkdir()
        (notes / "spec.md").write_text("第一行背景\n核心约束：仅限本机离线索引。")
        sel = self._select_vault(self.vault).json["vault"]
        vid = sel["id"]
        cfg = self.service.configure(
            self.owner,
            vid,
            {
                "expected_epoch": sel["epoch"],
                "enabled": True,
                "outputs": ["minutes"],
                "read_folders": ["Notes"],
                "purposes": ["ask", "understand"],
                "ack_local_visibility": True,
            },
        )
        search_res = self.client.post(
            f"/live/v2/vaults/{vid}/search",
            headers=self.h,
            json={"query": "离线索引", "explicit": True, "purpose": "ask"},
        )
        self.assertEqual(200, search_res.status_code, search_res.json)
        self.assertIn((vid, cfg["epoch"]), self.service.indexes.items)

        # Saving/applying a template bumps epoch and MUST evict old IndexPool entries.
        tpl = self.client.post(
            f"/live/v2/vaults/{vid}/templates",
            headers=self.h,
            json={"expected_epoch": cfg["epoch"], "name": "审计模板"},
        )
        self.assertEqual(200, tpl.status_code, tpl.json)
        self.assertEqual({}, self.service.indexes.items)

        # Populate index again at new epoch, then bind verified-id -> MUST evict old IndexPool entries too.
        new_epoch = tpl.json["vault"]["epoch"]
        self.client.post(
            f"/live/v2/vaults/{vid}/search",
            headers=self.h,
            json={"query": "离线索引", "explicit": True, "purpose": "understand"},
        )
        self.assertIn((vid, new_epoch), self.service.indexes.items)
        pub = self.service.export(
            self.owner,
            self.mid,
            {
                "vault_id": vid,
                "mode": "publish",
                "kinds": ["minutes"],
            },
        )["items"][0]
        bind_res = self.client.put(
            f"/live/v2/vaults/{vid}/verified-id",
            headers=self.h,
            json={
                "expected_epoch": new_epoch,
                "artifact_id": pub["id"],
                "uri": f"obsidian://open?vault=0123456789abcdef&file={pub['path']}",
                "confirmed_exact_page": True,
            },
        )
        self.assertEqual(200, bind_res.status_code, bind_res.json)
        self.assertEqual({}, self.service.indexes.items)

        # LocalIndex.refresh capacity overflow must rollback uncommitted FTS rows and stamps.
        (notes / "second.md").write_text("超限触发前的第二篇文档。")
        fs = VaultFS(self.vault, VaultFS.identify(self.vault))
        local_idx = LocalIndex()
        self.addCleanup(local_idx.close)
        real_stamp = fs.file_stamp

        def oversized_second(rel):
            dev, ino, size, mtime = real_stamp(rel)
            if rel.endswith("second.md"):
                return dev, ino, 257 * 1024 * 1024, mtime
            return dev, ino, size, mtime

        with patch.object(fs, "file_stamp", side_effect=oversized_second):
            with self.assertRaises(LiveError) as cap_err:
                local_idx.refresh(fs, ["Notes"], set(), set(), lambda: None)
            self.assertEqual(409, cap_err.exception.status)
        self.assertEqual({}, local_idx.stamps)
        self.assertEqual(
            0, local_idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0]
        )

        # P3-2: obsidian_share accepts ```json ... ``` fenced JSON from OpenAI-compatible gateways.
        from types import SimpleNamespace
        from live.model_budget import ModelBudget
        from live.workbench_runtime import TextModel

        cfg = ModelService(
            enabled=True,
            provider="openai_compatible",
            base_url="https://synthetic.invalid/v1",
            name="synthetic-model",
            api_key="synthetic-key",
        )
        self.wb.provider_settings.current = Services(search=SearchService(), model=cfg)
        self.wb.meeting_ask.sync_recipient()
        recipient = self.wb.meeting_ask.current_recipient()["recipient_id"]
        with self.wb.store.transaction() as db:
            m_row = self.wb.store._get(db, "wb_meeting", self.mid)
            m_row.update(
                permissions={
                    "model": True,
                    "model_recipient": recipient,
                    "updated_at": 10,
                }
            )
            self.wb.store._put(db, "wb_meeting", self.mid, m_row)
        text_model = TextModel(
            ModelBudget(path=str(self.root / "share-budget.sqlite3"), limit=8), cfg
        )
        self.addCleanup(text_model.close)
        self.wb.runtime = SimpleNamespace(model=text_model, stop_event=threading.Event())
        hit = self.client.post(
            f"/live/v2/vaults/{vid}/search",
            headers=self.h,
            json={"query": "离线索引", "explicit": True, "purpose": "ask"},
        ).json["results"][0]
        share_base = f"/live/v2/meetings/{self.mid}/vaults/{vid}"
        preview = self.client.post(
            f"{share_base}/model-preview",
            headers=self.h,
            json={
                "purpose": "ask",
                "question": "解释核心约束。",
                "selection": [
                    {
                        "path": hit["path"],
                        "line": hit["line"],
                        "block_id": hit["vault_lineage"]["block_id"],
                    }
                ],
            },
        )
        self.assertEqual(200, preview.status_code, preview.json)

        class FencedConn:
            sock = None

            def __init__(self, host, port, timeout):
                pass

            def connect(self):
                pass

            def close(self):
                pass

            def request(self, method, url, body, headers):
                pass

            def getresponse(self):
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": '```json\n{"text": "围栏代码块解析正常"}\n```'
                            }
                        }
                    ]
                }
                resp = io.BytesIO(json.dumps(payload).encode("utf-8"))
                resp.status = 200
                return resp

        with patch("live.obsidian_share.http.client.HTTPSConnection", FencedConn):
            sent = self.client.post(
                f"{share_base}/model-send",
                headers=self.h,
                json={"ticket": preview.json["ticket"], "consent": True},
            )
        self.assertEqual(200, sent.status_code, sent.json)
        self.assertEqual("围栏代码块解析正常", sent.json["text"])


class _StubAskModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        payload = json.loads(body["messages"][-1]["content"])
        utterances = payload.get("utterances") or []
        if utterances:
            out = {
                "status": "answered",
                "short_answer": utterances[0]["quote"],
                "evidence_ids": [u["id"] for u in utterances],
                "gap": "",
            }
        else:
            out = {
                "status": "missing",
                "short_answer": "未找到依据",
                "evidence_ids": [],
                "gap": "",
            }
        encoded = json.dumps(
            {"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *args):
        return


class AskMeetingPurgeAudit1225Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubAskModelHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        env = patch.dict(
            os.environ,
            {
                "ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{self.server.server_port}",
                "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                "ZSJH_LIVE_MODEL_NAME": "synthetic-ask-model",
                "ZSJH_LIVE_MODEL_API_KEY": "",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_SEARCH_APPROVED": "false",
                "ZSJH_WB_SEARCH_PROVIDER": "tavily",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "ZSJH_LIVE_MODEL_USAGE_DB": str(self.root / "usage.sqlite3"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

        self.db_path = self.root / "state.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
            },
        )
        self.store = self.app.extensions["live_store"]
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.wb = self.app.extensions["workbench"]
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.client = self.app.test_client()

    def _api(self, method, path, body=None, *, status=200):
        resp = self.client.open(
            "/live/v2/" + path, method=method, headers=self.h, json=body
        )
        self.assertEqual(status, resp.status_code, resp.get_json())
        return resp.get_json()

    def _create_ended_meeting(self, title, quote):
        mid = self.wb.create(
            self.owner, NewMeeting(title=title, data_scope="synthetic")
        )["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u1", text=quote))
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            m.update(state="ended")
            self.wb._save(db, m)
        return mid

    def test_p2_20_delete_meeting_physically_deletes_dedicated_sessions_and_scrubs_cross_meeting_questions(
        self,
    ):
        m_del = self._create_ended_meeting("专项甲评审", "甲评审结论：采用双通道校验。")
        m_keep = self._create_ended_meeting("常规乙复盘", "乙复盘结论：保留每日巡检。")
        recipient = self._api("GET", "settings/memory/history")["recipient"][
            "recipient_id"
        ]
        for mid in (m_del, m_keep):
            self._api(
                "PUT",
                f"settings/memory/history/{mid}",
                {"allowed": True, "recipient_id": recipient},
            )

        # 1. Dedicated session opened from m_del (both answered cloud turn and local turn via history exclusion on open_global(m_del)).
        sid_del = self._api(
            "POST", f"meetings/{m_del}/ask/workspace-session", {}, status=201
        )["session_id"]
        ans_del = self._api(
            "POST",
            "ask",
            {"session_id": sid_del, "question": "敏感哨兵赤狐：甲评审结论怎么定的？"},
        )
        self._api(
            "POST",
            "ask",
            {"session_id": sid_del, "turn_id": ans_del["turn_id"], "display": True},
        )
        self._api(
            "PUT",
            f"settings/memory/history/{m_del}",
            {"allowed": False, "excluded": True, "recipient_id": recipient},
        )
        sid_del_local = self._api(
            "POST", "ask/session", {"meeting_id": m_del}, status=201
        )["session_id"]
        local_del = self._api(
            "POST",
            "ask",
            {
                "session_id": sid_del_local,
                "scope_meeting_id": m_del,
                "question": "敏感哨兵白虎：被排除会议的本地提问？",
            },
        )
        self.assertEqual("local", local_del["status"])

        # Re-allow m_del briefly to record Turn 1 of cross-meeting global session, then exclude again to record local Turn 3.
        self._api(
            "PUT",
            f"settings/memory/history/{m_del}",
            {"allowed": True, "excluded": False, "recipient_id": recipient},
        )
        sid_mix = self._api("POST", "ask/session", {}, status=201)["session_id"]
        t1 = self._api(
            "POST",
            "ask",
            {
                "session_id": sid_mix,
                "question": "敏感哨兵青鸾：《专项甲评审》双通道校验怎么定的？",
            },
        )
        self._api(
            "POST",
            "ask",
            {"session_id": sid_mix, "turn_id": t1["turn_id"], "display": True},
        )
        t2 = self._api(
            "POST",
            "ask",
            {
                "session_id": sid_mix,
                "question": "《常规乙复盘》每日巡检怎么定的？",
            },
        )
        self._api(
            "POST",
            "ask",
            {"session_id": sid_mix, "turn_id": t2["turn_id"], "display": True},
        )
        self._api(
            "PUT",
            f"settings/memory/history/{m_del}",
            {"allowed": False, "excluded": True, "recipient_id": recipient},
        )
        t3 = self._api(
            "POST",
            "ask",
            {
                "session_id": sid_mix,
                "scope_meeting_id": m_del,
                "question": "敏感哨兵玄武：限定在被删会议内的本地拒绝轮次？",
            },
        )
        self.assertEqual("local", t3["status"])

        # Delete m_del.
        self._api("DELETE", f"meetings/{m_del}", {"confirmation": m_del})

        # Both dedicated sessions (sid_del and sid_del_local) are physically gone.
        self._api("GET", f"ask/session/{sid_del}", status=409)
        self._api("GET", f"ask/session/{sid_del_local}", status=409)
        listed = self._api("GET", "ask/sessions")["sessions"]
        self.assertEqual([sid_mix], [s["session_id"] for s in listed])
        self.assertEqual("《常规乙复盘》每日巡检怎么定的？", listed[0]["title"])

        # Surviving cross-meeting session keeps Turn 2 on m_keep and forgets Turn 1 & Turn 3 with empty question.
        mix_detail = self._api("GET", f"ask/session/{sid_mix}")
        self.assertEqual(
            ["forgotten", "answered", "forgotten"],
            [t["status"] for t in mix_detail["turns"]],
        )
        self.assertEqual("", mix_detail["turns"][0]["question"])
        self.assertEqual("", mix_detail["turns"][2]["question"])
        self.assertEqual(
            "《常规乙复盘》每日巡检怎么定的？", mix_detail["turns"][1]["question"]
        )
        self.assertEqual("乙复盘结论：保留每日巡检。", mix_detail["turns"][1]["answer"])

        # Verify zero residual sentinels in SQLite records and WAL-checkpointed file bytes.
        with self.store.read_transaction() as db:
            all_rows = db.execute("SELECT kind,id,data FROM records").fetchall()
            dumped = json.dumps([tuple(r) for r in all_rows], ensure_ascii=False)
            for sentinel in ("敏感哨兵赤狐", "敏感哨兵白虎", "敏感哨兵青鸾", "敏感哨兵玄武"):
                self.assertNotIn(sentinel, dumped)
        self.runtime.close()
        self.store.close()
        raw_bytes = self.db_path.read_bytes()
        for sentinel in ("敏感哨兵赤狐", "敏感哨兵白虎", "敏感哨兵青鸾", "敏感哨兵玄武"):
            self.assertNotIn(sentinel.encode("utf-8"), raw_bytes)


if __name__ == "__main__":
    unittest.main()
