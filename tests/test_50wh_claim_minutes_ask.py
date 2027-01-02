"""50WH regression, parity, N-1 -> N upgrade, and harsh-condition tests for:
- live/claim_audit.py
- live/minutes_pipeline.py
- live/meeting_references.py
- live/reference_parser.py
- live/meeting_ask.py
- live/meeting_ask_evidence.py

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import copy
import http.server
from tests.loopback_http import LoopbackThreadingHTTPServer
import io
import json
import os
import re
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from live.claim_audit import (
    _norm_punct_ws,
    _specific_entity_terms,
    _term_jaccard,
    consolidate_candidates,
)
from live.meeting_ask import AskRequest, GRANT_KIND, MeetingAsk
from live.meeting_ask_evidence import MeetingAskEvidence, _title_pattern
from live.meeting_references import MeetingReferences, remove_materials
from live.minutes_pipeline import connect_actions, threads
from live.model_budget import ModelBudget
from live.provider_settings import ModelService, ProviderSettings
from live.reference_parser import MAX_CHUNKS, MAX_TEXT_CHARS, parse_reference_document
from live.store import LiveError, LiveStore, fts_segment_tokens
from tests.workbench_search_fixture import offline_workbench
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import TextModel


def _reference_consolidate_candidates(raw_candidates, valid_sids, *, max_candidates=60):
    """Exact pre-50WH O(C^2) reference implementation for parity verification."""
    merged = []
    for raw in raw_candidates:
        sid = raw["s"]
        if sid not in valid_sids:
            continue
        rel = [r for r in raw.get("related_s", []) if r in valid_sids and r != sid]
        cand = {**raw, "related_s": rel, "origins": [raw["origin"]], "dual_hit": False}
        norm_obj = _norm_punct_ws(cand["object"]).lower()
        cand_terms = _specific_entity_terms(cand["object"] + " " + cand["title"])

        matched_existing = None
        for ex in merged:
            same_anchor = ex["s"] == sid
            ex_obj = _norm_punct_ws(ex["object"]).lower()
            ex_terms = _specific_entity_terms(ex["object"] + " " + ex["title"])
            same_obj = bool(norm_obj and ex_obj and (norm_obj == ex_obj or norm_obj in ex_obj or ex_obj in norm_obj))
            high_term_overlap = bool(cand_terms and ex_terms and _term_jaccard(cand_terms, ex_terms) >= 0.45)
            if same_anchor and (same_obj or high_term_overlap):
                matched_existing = ex
                break

        if matched_existing is not None:
            if cand["origin"] not in matched_existing["origins"]:
                matched_existing["origins"].append(cand["origin"])
            if {"open_claims", "adversarial_gaps"} <= set(matched_existing["origins"]):
                matched_existing["dual_hit"] = True
            if cand["severity"] == "high":
                matched_existing["severity"] = "high"
            for rs in [cand["s"], *cand["related_s"]]:
                if rs != matched_existing["s"] and rs not in matched_existing["related_s"]:
                    matched_existing["related_s"].append(rs)
            if cand["origin"] == "adversarial_gaps" and matched_existing["origin"] != "adversarial_gaps":
                matched_existing["title"] = cand["title"]
                matched_existing["impact"] = cand["impact"]
                matched_existing["needed_evidence"] = cand["needed_evidence"]
                matched_existing["origin"] = "adversarial_gaps"
        else:
            merged.append(cand)

    if len(merged) <= max_candidates:
        return merged

    by_tier_win = {}
    win_ids = sorted({c["win_idx"] for c in merged})
    for c in merged:
        tier = 0 if c.get("dual_hit") else (1 if c.get("severity") == "high" else 2)
        by_tier_win.setdefault((tier, c["win_idx"]), []).append(c)

    selected = []
    for tier in (0, 1, 2):
        queues = [by_tier_win.get((tier, w), []) for w in win_ids]
        cursors = [0] * len(queues)
        while len(selected) < max_candidates:
            progressed = False
            for qi, queue in enumerate(queues):
                if cursors[qi] < len(queue):
                    selected.append(queue[cursors[qi]])
                    cursors[qi] += 1
                    progressed = True
                    if len(selected) >= max_candidates:
                        break
            if not progressed:
                break
        if len(selected) >= max_candidates:
            break
    return selected


def _reference_connect_actions(facts):
    """Exact pre-50WH O(N^2) reference implementation for parity verification."""
    actions = [f for f in facts if f["kind"] == "action"]

    def overlap(a, b):
        return (
            a["segment_id"] == b["segment_id"]
            and a["revision"] == b["revision"]
            and max(a["start"], b["start"]) < min(a["end"], b["end"])
        )

    for f in facts:
        if f["kind"] == "decision":
            f["action_ids"] = [
                a["id"]
                for a in actions
                if a["fields"].get("deliverable")
                and any(
                    a["fields"]["deliverable"] in d["quote"] and overlap(d, r)
                    for d in f["source_refs"]
                    for r in a["source_refs"]
                )
            ]
        if f["kind"] == "action":
            f["role_claims"] = [
                {
                    "role": key,
                    "value": value,
                    "state": "grounded",
                    "source_refs": f["field_sources"].get(key, []),
                }
                for key, value in f["roles"].items()
            ]
            for ref in f["source_refs"]:
                if ref.get("disputed") or ref["relation"] not in ("direct", "qualified"):
                    continue
                for role, pattern in (
                    ("assigned", r"(?:^|[，。；,;])你(?:来|牵头|负责)"),
                    (
                        "accepted",
                        r"(?:^|[，。；,;\s])(?:[^。；;！？!?「」“”\n]{0,40}?)我(?:(?:来|会)?(?:负责|牵头|认领|跟进)|(?:来|会)(?:安排|约|组织|联系|准备|提交|交付|完成|整理|汇总|编写|给|写|处理|做|交))",
                    ),
                    ("recipient", r"(?:交给|发给|送给)我"),
                ):
                    if role not in f["roles"] and re.search(pattern, ref["quote"]):
                        if role == "accepted" and re.search(
                            r"(?:让|叫|要|说|安排|通知|指派)我|(?:他|她)说",
                            ref["quote"],
                        ):
                            continue
                        f["role_claims"].append(
                            {"role": role, "state": "unresolved_reference", "source_refs": [ref]}
                        )
    return facts


class ClaimAudit50WHTests(unittest.TestCase):
    def test_consolidate_candidates_exact_parity_including_title_overwrite_cascade(self):
        valid_sids = {f"S{i}" for i in range(1, 80)}
        raw = [
            # Three-step cascade on S1: open_claims -> adversarial_gaps rewrites title -> 3rd matches new title terms!
            {
                "s": "S1", "related_s": ["S2", "S999", "S1"],
                "object": "星桥网关", "title": "旧标题关于延时说明",
                "impact": "低", "needed_evidence": "日志",
                "severity": "medium", "origin": "open_claims", "win_idx": 0,
            },
            {
                "s": "S1", "related_s": ["S3"],
                "object": "星桥-网关", "title": "蓝海证书双向校验与熔断阈值",
                "impact": "高", "needed_evidence": "审计报告",
                "severity": "high", "origin": "adversarial_gaps", "win_idx": 1,
            },
            {
                "s": "S1", "related_s": ["S4"],
                "object": "蓝海证书", "title": "蓝海证书双向校验与熔断阈值核查",
                "impact": "中", "needed_evidence": "配置文件",
                "severity": "medium", "origin": "open_claims", "win_idx": 2,
            },
            # Invalid sid must be ignored
            {
                "s": "S999", "related_s": [],
                "object": "无效对象", "title": "无效标题",
                "impact": "", "needed_evidence": "",
                "severity": "high", "origin": "open_claims", "win_idx": 0,
            },
        ]
        # Add 180 mixed candidates across distinct & overlapping sids to exercise cap & round-robin
        for i in range(180):
            sid = f"S{(i % 45) + 2}"
            raw.append({
                "s": sid,
                "related_s": [f"S{((i + 3) % 45) + 2}"],
                "object": f"合成对象{(i % 25)}" if i % 7 != 0 else "",
                "title": f"关于海若算力双活模块{(i % 20)}与星河节点参数核对",
                "impact": f"影响{i}",
                "needed_evidence": f"证据{i}",
                "severity": "high" if i % 4 == 0 else "medium",
                "origin": "open_claims" if i % 2 == 0 else "adversarial_gaps",
                "win_idx": i % 4,
            })

        for cap in (20, 60, 500):
            expected = _reference_consolidate_candidates(copy.deepcopy(raw), valid_sids, max_candidates=cap)
            actual = consolidate_candidates(copy.deepcopy(raw), valid_sids, max_candidates=cap)
            self.assertEqual(actual, expected, f"parity mismatch for cap={cap}")

    def test_consolidate_candidates_huge_scale_speed(self):
        count = 1500
        valid_sids = {f"S{i}" for i in range(1, count + 1)}
        raw = [
            {
                "s": f"S{(i % 750) + 1}",
                "related_s": [],
                "object": f"星桥模块{i % 300}验收指标",
                "title": f"关于星桥模块{i % 300}切流阈值确认",
                "impact": "影响上线",
                "needed_evidence": "压测数据",
                "severity": "high" if i % 5 == 0 else "medium",
                "origin": "open_claims" if i % 2 == 0 else "adversarial_gaps",
                "win_idx": i % 4,
            }
            for i in range(count)
        ]
        t0 = time.perf_counter()
        out = consolidate_candidates(raw, valid_sids)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(out), 60)
        self.assertLess(elapsed_ms, 500.0, f"consolidate_candidates(C={count}) took {elapsed_ms:.1f}ms")


class MinutesPipeline50WHTests(unittest.TestCase):
    def test_connect_actions_exact_parity_and_order_preservation(self):
        facts = [
            {
                "id": "a-1", "kind": "action",
                "fields": {"deliverable": "灰度清单"},
                "roles": {"owner": "张工"}, "field_sources": {"owner": [{"segment_id": "s1", "revision": 1}]},
                "source_refs": [
                    {"segment_id": "s1", "revision": 1, "start": 0, "end": 20, "quote": "你来负责灰度清单", "relation": "direct"},
                    {"segment_id": "s1", "revision": 1, "start": 10, "end": 30, "quote": "我来提交灰度清单", "relation": "direct"},
                ],
            },
            {
                "id": "a-2", "kind": "action",
                "fields": {"deliverable": ""},
                "roles": {}, "field_sources": {},
                "source_refs": [
                    {"segment_id": "s1", "revision": 1, "start": 0, "end": 20, "quote": "他说我来负责", "relation": "direct"},
                ],
            },
            {
                "id": "a-3", "kind": "action",
                "fields": {"deliverable": "压测报告"},
                "roles": {}, "field_sources": {},
                "source_refs": [
                    {"segment_id": "s1", "revision": 1, "start": 15, "end": 40, "quote": "发给我压测报告", "relation": "qualified"},
                    {"segment_id": "s2", "revision": 2, "start": 0, "end": 15, "quote": "压测报告第二版", "relation": "direct"},
                ],
            },
            {
                "id": "a-4", "kind": "action",
                "fields": {"deliverable": "压测报告"},
                "roles": {}, "field_sources": {},
                "source_refs": [
                    # Wrong revision vs decision on s2 rev 1
                    {"segment_id": "s2", "revision": 1, "start": 0, "end": 10, "quote": "压测报告旧版", "relation": "direct"},
                ],
            },
            {
                "id": "d-1", "kind": "decision",
                "fields": {}, "roles": {}, "field_sources": {},
                "source_refs": [
                    {"segment_id": "s1", "revision": 1, "start": 5, "end": 25, "quote": "确认灰度清单和压测报告周五交付", "relation": "direct"},
                    {"segment_id": "s1", "revision": 1, "start": 12, "end": 35, "quote": "灰度清单必须包含指标", "relation": "direct"},
                ],
            },
            {
                "id": "d-2", "kind": "decision",
                "fields": {}, "roles": {}, "field_sources": {},
                "source_refs": [
                    {"segment_id": "s2", "revision": 2, "start": 5, "end": 12, "quote": "按压测报告结论发布", "relation": "direct"},
                ],
            },
        ]
        expected = _reference_connect_actions(copy.deepcopy(facts))
        actual = connect_actions(copy.deepcopy(facts))
        self.assertEqual(actual, expected)
        # Verify deduplication and exact order
        d1 = next(f for f in actual if f["id"] == "d-1")
        self.assertEqual(d1["action_ids"], ["a-1", "a-3"])

    def test_connect_actions_huge_scale_and_threads_precomputed_spans(self):
        facts = []
        for i in range(1000):
            facts.append({
                "id": f"a-{i}", "kind": "action",
                "fields": {"deliverable": f"交付物{i:04d}"},
                "roles": {}, "field_sources": {},
                "source_refs": [{
                    "segment_id": f"seg-{i % 250}", "revision": 1,
                    "start": 0, "end": 20, "quote": f"我来负责交付物{i:04d}", "relation": "direct",
                }],
            })
            facts.append({
                "id": f"d-{i}", "kind": "decision",
                "fields": {}, "roles": {}, "field_sources": {},
                "source_refs": [{
                    "segment_id": f"seg-{i % 250}", "revision": 1,
                    "start": 5, "end": 15, "quote": f"确认交付物{i:04d}按期上线", "relation": "direct",
                }],
            })
        t0 = time.perf_counter()
        connect_actions(facts)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 300.0)
        self.assertEqual(sum(len(f["action_ids"]) for f in facts if f["kind"] == "decision"), 1000)

        # Verify threads() with unsorted catalogue offsets and empty source_refs
        catalogue = {
            1: {"span": 1, "segment_id": "seg-0", "offset": 100, "revision": 1, "text": "后段", "disputed": False},
            2: {"span": 2, "segment_id": "seg-0", "offset": 0, "revision": 1, "text": "前段", "disputed": False},
            3: {"span": 3, "segment_id": "seg-1", "offset": 0, "revision": 1, "text": "第二句", "disputed": False},
        }
        tfacts = [
            {"id": "f0", "kind": "decision", "topic": "空", "text": "无引用", "linkage": "independent", "fields": {}, "source_refs": []},
            {"id": "f1", "kind": "decision", "topic": "甲", "text": "先定前段", "linkage": "independent", "fields": {},
             "source_refs": [{"segment_id": "seg-0", "revision": 1, "start": 10, "end": 20, "quote": "前段", "relation": "direct"}]},
            {"id": "f2", "kind": "decision", "topic": "甲", "text": "后改后段", "linkage": "correction", "fields": {},
             "source_refs": [{"segment_id": "seg-0", "revision": 1, "start": 110, "end": 120, "quote": "后段", "relation": "direct"}]},
            {"id": "f3", "kind": "decision", "topic": "甲", "text": "再改第三句", "linkage": "correction", "fields": {},
             "source_refs": [{"segment_id": "seg-1", "revision": 1, "start": 5, "end": 15, "quote": "第二句", "relation": "direct"}]},
        ]
        seen_calls = []

        def fake_call(stage, prompt, payload, schema, validate):
            seen_calls.append((payload["new"]["raw_ids"], [e["raw_ids"] for e in payload["earlier"]]))
            return []

        threads(tfacts, catalogue, fake_call)
        # f2 has span 1 (offset 100), f1 has span 2 (offset 0), f3 has span 3.
        # Only f3 (span 3) has earlier spans < 3 (span 1 and span 2)!
        self.assertEqual(seen_calls, [([3], [[1], [2]])])


class MeetingReferences50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_wb(self, db_name="state.sqlite3"):
        store = LiveStore(self.root / db_name)
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = offline_workbench(store, self.root / "meetings", {"model_enabled": True, "search_enabled": True})
        return store, wb, owner

    def test_n_minus_1_dirty_state_upgrade_backfill_and_rollback_resync(self):
        db_path = self.root / "legacy_n_minus_1.sqlite3"
        store = LiveStore(db_path)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = offline_workbench(store, self.root / "meetings", {"model_enabled": True, "search_enabled": True})
        m1 = wb.create(owner, NewMeeting(title="升级前会议一", data_scope="synthetic"))
        m2 = wb.create(owner, NewMeeting(title="升级前会议二", data_scope="synthetic"))

        # Simulate genuine N-1 state: DROP wb_local_passage_meta and insert legacy passages directly
        with store.transaction() as db:
            db.execute("DROP TABLE IF EXISTS wb_local_passage_meta")
            db.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-legacy-1", m1["id"], "legacy_spec.md", 3, 1000.0, ""),
            )
            db.executemany(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                [
                    (m1["id"], "local-legacy-1", "c-0000", 0, "第 1 节", "开头介绍普通说明"),
                    (m1["id"], "local-legacy-1", "c-0001", 1, "第 2 节", "星桥指标 LEGACY_OK 阈值"),
                    (m1["id"], "local-legacy-1", "c-0002", 2, "第 3 节", "结尾附录补充"),
                ],
            )
            db.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-legacy-2", m2["id"], "other.md", 1, 1001.0, ""),
            )
            db.execute(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                (m2["id"], "local-legacy-2", "c-0000", 0, "第 1 节", "另一场星桥内容"),
            )

        # Upgrade: new MeetingReferences initializes & auto-backfills wb_local_passage_meta
        refs = MeetingReferences(wb)
        with store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage_meta").fetchone()[0], 4)

        # Re-open idempotency: second init must not bump write_version
        v_before = store.write_version
        refs2 = MeetingReferences(wb)
        self.assertEqual(store.write_version, v_before)

        # Verify locate(), short 2-char CJK search(), and 3+ char FTS search() work cleanly
        loc = refs2.locate(owner, m1["id"], "local-legacy-1", "c-0001")
        self.assertEqual([c["chunk_id"] for c in loc["chunks"]], ["c-0000", "c-0001", "c-0002"])
        short_hits = refs2.search(owner, m1["id"], "星桥")["hits"]
        self.assertEqual(len(short_hits), 1)
        self.assertEqual(short_hits[0]["chunk_id"], "c-0001")
        fts_hits = refs2.search(owner, m1["id"], "LEGACY_OK")["hits"]
        self.assertEqual(len(fts_hits), 1)

        # Verify query plans use indexed wb_local_passage_meta (zero FTS full table scan!)
        with store.read_transaction(fenced=True) as db:
            loc_plan = " | ".join(
                str(r[3]) for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT ordinal FROM wb_local_passage_meta WHERE meeting_id=? AND doc_id=? AND chunk_id=?",
                    (m1["id"], "local-legacy-1", "c-0001"),
                )
            )
            self.assertIn("idx_wb_local_passage_meta_chunk", loc_plan)
            short_plan = " | ".join(
                str(r[3]) for r in db.execute(
                    """EXPLAIN QUERY PLAN SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                       FROM wb_local_material d JOIN wb_local_passage_meta p
                         ON p.meeting_id=d.meeting_id AND p.doc_id=d.doc_id
                       WHERE d.meeting_id=? AND instr(lower(p.text),lower(?))>0
                       ORDER BY d.created_at, p.ordinal LIMIT 31""",
                    (m1["id"], "星桥"),
                )
            )
            self.assertIn("idx_wb_local_passage_meta_", short_plan)
            self.assertNotIn("SCAN wb_local_passage VIRTUAL TABLE", short_plan)

        # Simulate rollback -> N-1 writer adds a row directly -> re-upgrade resyncs cleanly
        with store.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-rb-1", m2["id"], "rollback.md", 1, 1002.0, ""),
            )
            db.execute(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                (m2["id"], "local-rb-1", "c-0000", 0, "第 1 节", "回退期写入的青岚文本"),
            )
        refs3 = MeetingReferences(wb)
        self.assertEqual(len(refs3.search(owner, m2["id"], "青岚")["hits"]), 1)

        # Delete removes cleanly from BOTH wb_local_passage and wb_local_passage_meta
        refs3.delete(owner, m1["id"], "local-legacy-1")
        with store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage WHERE meeting_id=?", (m1["id"],)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage_meta WHERE meeting_id=?", (m1["id"],)).fetchone()[0], 0)
            # m2 data untouched
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage WHERE meeting_id=?", (m2["id"],)).fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage_meta WHERE meeting_id=?", (m2["id"],)).fetchone()[0], 2)

        # FTS5 rebuild keeps rowids synced and subsequent delete cleans both tables
        with store.transaction() as db:
            db.execute("INSERT INTO wb_local_passage(wb_local_passage) VALUES('rebuild')")
        refs3.delete(owner, m2["id"], "local-legacy-2")
        with store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage WHERE doc_id='local-legacy-2'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage_meta WHERE doc_id='local-legacy-2'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage WHERE doc_id='local-rb-1'").fetchone()[0], 1)
        store.close()

    def test_huge_account_and_low_cache_device_reference_ops(self):
        store, wb, owner = self._make_wb("huge_refs.sqlite3")
        mids = [wb.create(owner, NewMeeting(title=f"参考会议{i}", data_scope="synthetic"))["id"] for i in range(60)]
        target_mid = mids[7]
        target_doc = wb.local_materials.attach(
            owner, target_mid, "target.md",
            ("\n".join(f"# 第{i}节\n{'星桥目标参数' if i == 25 else '常规技术文档段落'}编号{i}" for i in range(50))).encode(),
        )
        # Seed 3,000+ passages across other meetings
        with store.transaction() as db:
            base = db.execute("SELECT COALESCE(MAX(rowid), 0) FROM wb_local_passage").fetchone()[0]
            rows = []
            for idx, mid in enumerate(mids):
                if mid == target_mid:
                    continue
                doc_id = f"local-bulk-{idx:03d}"
                db.execute(
                    "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                    (doc_id, mid, f"bulk_{idx}.md", 60, 1000.0 + idx, ""),
                )
                for c in range(60):
                    base += 1
                    rows.append((base, mid, doc_id, f"c-{c:04d}", c, f"第{c}节", f"批量参考文本第{idx}份第{c}段"))
            db.executemany(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                rows,
            )
            db.executemany(
                "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                rows,
            )
        # Simulate constrained device with tiny 512 KB cache
        with store.read_transaction(fenced=True) as db:
            db.execute("PRAGMA cache_size=-512")

        t0 = time.perf_counter()
        loc = wb.local_materials.locate(owner, target_mid, target_doc["doc_id"], "c-0025")
        loc_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(loc["chunks"]), 3)
        self.assertLess(loc_ms, 50.0)

        t0 = time.perf_counter()
        sr = wb.local_materials.search(owner, target_mid, "星桥")
        sr_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(sr["hits"]), 1)
        self.assertLess(sr_ms, 50.0)

        # Removing materials from a meeting with zero attachments stays O(1)
        empty_mid = wb.create(owner, NewMeeting(title="无附件会议", data_scope="synthetic"))["id"]
        t0 = time.perf_counter()
        with store.transaction() as db:
            remove_materials(db, empty_mid)
        rm_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(rm_ms, 50.0)


class ReferenceParser50WHTests(unittest.TestCase):
    def test_lazy_pypdf_import_keeps_pypdf_unloaded_at_boot(self):
        repo_root = str(Path(__file__).resolve().parents[1])
        code = (
            "import sys; import live.reference_parser as rp; "
            "assert 'pypdf' not in sys.modules, 'pypdf eagerly imported!'; "
            "assert rp.MAX_TEXT_CHARS == 2_000_000 and rp.MAX_CHUNKS == 5000; "
            "print('OK')"
        )
        out = subprocess.check_output(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": repo_root},
            text=True,
        ).strip()
        self.assertEqual(out, "OK")

    def test_adversarial_10mb_markdown_and_non_pdf_resource_caps(self):
        # 1. 10 MB Markdown rejected rapidly with 413
        big_md = ("# 章节\n星桥网关配置指标详情说明。\n" * 250_000).encode("utf-8")
        self.assertGreater(len(big_md), 10 * 1024 * 1024)
        t0 = time.perf_counter()
        with self.assertRaises(LiveError) as caught:
            parse_reference_document("adversarial_10mb.md", big_md)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(caught.exception.status, 413)
        self.assertLess(elapsed_ms, 200.0)

        # 2. > MAX_TEXT_CHARS ASCII txt (< 8 MB raw bytes, > 2M chars) rejected with 413
        big_txt = (b"a" * (MAX_TEXT_CHARS + 10))
        with self.assertRaises(LiveError) as caught_txt:
            parse_reference_document("over_chars.txt", big_txt)
        self.assertEqual(caught_txt.exception.status, 413)

        # 3. > MAX_CHUNKS Markdown sections (< 2M chars) rejected with 413
        many_sections = ("\n".join(f"# H{i}\nbody{i}" for i in range(MAX_CHUNKS + 5))).encode("utf-8")
        with self.assertRaises(LiveError) as caught_sec:
            parse_reference_document("many_sections.md", many_sections)
        self.assertEqual(caught_sec.exception.status, 413)

        # 4. DOCX > MAX_TEXT_CHARS rejected with 413
        para = "<w:p><w:r><w:t>" + ("x" * 20_000) + "</w:t></w:r></w:p>"
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{para * 105}</w:body></w:document>"
        ).encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", doc_xml)
        with self.assertRaises(LiveError) as caught_docx:
            parse_reference_document("over_chars.docx", buf.getvalue())
        self.assertEqual(caught_docx.exception.status, 413)

        # 5. PPTX > MAX_CHUNKS rejected with 413 (1 slide with huge text > 2M chars)
        big_slide = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree><p:sp><p:txBody>"
            + ("<a:p><a:r><a:t>" + ("y" * 25_000) + "</a:t></a:r></a:p>") * 85
            + "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
        ).encode("utf-8")
        pbuf = io.BytesIO()
        with zipfile.ZipFile(pbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ppt/slides/slide1.xml", big_slide)
        with self.assertRaises(LiveError) as caught_pptx:
            parse_reference_document("over_chars.pptx", pbuf.getvalue())
        self.assertEqual(caught_pptx.exception.status, 413)


class MeetingAskAndEvidence50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _build_env(self, name="ask.sqlite3"):
        store = LiveStore(self.root / name)
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = offline_workbench(store, self.root / "meetings", {"model_enabled": True, "search_enabled": True})
        settings = ProviderSettings(self.root / "settings.json")
        ask = MeetingAsk(wb, settings)
        self.addCleanup(ask.close)
        return store, wb, settings, ask, owner

    def test_history_settings_batch_prefetch_parity_and_bounded_sql(self):
        store, wb, _settings, ask, owner = self._build_env("hs.sqlite3")
        rid = ask.current_recipient()["recipient_id"]
        with store.transaction() as db:
            ask.set_history_default(db, owner, rid, True)
            for i in range(150):
                mid = f"wb-hs-{i:04d}"
                state = "ended" if i % 5 != 0 else "active"
                mode = "demo" if i == 149 else "work"
                store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": owner["project_id"], "title": f"历史设置会{i}",
                    "state": state, "mode": mode, "data_scope": "synthetic",
                    "created_at": 1_700_000_000.0 + i, "updated_at": 1_700_000_000.0 + i,
                    "coordinator_state": "idle", "recordings": [], "permissions": {},
                })
                if i % 6 == 0:
                    store._put(db, GRANT_KIND, f"{owner['id']}:{mid}", {
                        "meeting_id": mid, "recipient_id": rid, "allowed": False, "excluded": True, "version": "ex",
                    })
                elif i % 6 == 1:
                    store._put(db, GRANT_KIND, f"{owner['id']}:{mid}", {
                        "meeting_id": mid, "recipient_id": rid, "allowed": True, "excluded": False, "version": "ok",
                    })
                elif i % 6 == 2:
                    store._put(db, GRANT_KIND, f"{owner['id']}:{mid}", {
                        "meeting_id": mid, "recipient_id": "old-recipient", "allowed": True, "excluded": False, "version": "old",
                    })
            # Another principal's grant with prefix collision check (owner['id'] + 'x:...')
            store._put(db, GRANT_KIND, f"{owner['id']}x:wb-hs-0001", {
                "meeting_id": "wb-hs-0001", "recipient_id": rid, "allowed": False, "excluded": True, "version": "other",
            })

        # Count SQL statements executed by history_settings()
        sql_count = 0

        def trace(_sql):
            nonlocal sql_count
            sql_count += 1

        # Warm read pool
        with store.read_transaction() as db:
            db.execute("SELECT 1").fetchone()
        with store._pool_lock:
            for c in (*store._read_pool, *store._write_pool):
                c.set_trace_callback(trace)
        try:
            res = ask.history_settings(owner)
        finally:
            with store._pool_lock:
                for c in (*store._read_pool, *store._write_pool):
                    c.set_trace_callback(None)

        self.assertLessEqual(sql_count, 20, f"Expected O(1) SQL queries, got {sql_count}")
        self.assertEqual(len(res["meetings"]), 149)  # excludes mode=='demo'
        self.assertTrue(res["default_allowed"])
        # Verify exact per-meeting parity against _history_policy
        with store.read_transaction() as db:
            for row in res["meetings"]:
                _, allowed, excluded = ask._history_policy(db, owner, row["meeting_id"], rid)
                self.assertEqual((row["allowed"], row["excluded"]), (allowed, excluded), row["meeting_id"])

    def test_pooled_model_sessions_slow_wan_and_midflight_disconnect_recovery(self):
        state = {"accepts": 0, "requests": 0, "rtt_ms": 0, "drop_next": False}

        class KeepAliveServer(LoopbackThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

            def get_request(self):
                conn, addr = super().get_request()
                state["accepts"] += 1
                if state["rtt_ms"] > 0:
                    time.sleep((state["rtt_ms"] * 2) / 1000.0)
                return conn, addr

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                state["requests"] += 1
                if state["drop_next"]:
                    state["drop_next"] = False
                    self.close_connection = True
                    return
                if state["rtt_ms"] > 0:
                    time.sleep(state["rtt_ms"] / 1000.0)
                content = json.dumps({
                    "status": "answered", "short_answer": "按千分之五切流。", "evidence_ids": [1], "gap": "",
                }, ensure_ascii=False)
                body = json.dumps({
                    "id": "cmpl-test", "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        server = KeepAliveServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        store, wb, _settings, ask, owner = self._build_env("pool.sqlite3")
        base_url = f"http://127.0.0.1:{port}/v1"
        cfg_a = ModelService(provider="openai_compatible", name="ask-a", base_url=base_url, api_key="fixture-ask-pool-a", enabled=True)
        cfg_b = ModelService(provider="openai_compatible", name="ask-b", base_url=base_url, api_key="fixture-ask-pool-b", enabled=True)
        budget = ModelBudget(path=self.root / "pool-usage.sqlite3", limit="unlimited")
        self.addCleanup(budget.close)
        runtime_model = TextModel(budget, ModelService(
            provider="openai_compatible", name="rt", base_url=base_url, api_key="fixture-ask-runtime", enabled=True
        ))
        self.addCleanup(runtime_model.close)
        wb.runtime = type("RT", (), {"model": runtime_model})()

        m = wb.create(owner, NewMeeting(title="池化验证会", data_scope="synthetic"))
        wb.utterance(owner, m["id"], Utterance(segment_id="s1", text="星桥网关切流阈值定为千分之五。"))
        wb.control(owner, m["id"], "end")

        with store.transaction() as db:
            for cfg in (cfg_a, cfg_b):
                rid = ask._recipient(db, cfg)["recipient_id"]
                store._put(db, GRANT_KIND, f"{owner['id']}:{m['id']}", {
                    "meeting_id": m["id"], "recipient_id": rid, "allowed": True, "excluded": False, "version": cfg.name,
                })

        # Authorize cfg_a explicitly
        with store.transaction() as db:
            rid_a = ask._recipient(db, cfg_a)["recipient_id"]
            store._put(db, GRANT_KIND, f"{owner['id']}:{m['id']}", {
                "meeting_id": m["id"], "recipient_id": rid_a, "allowed": True, "excluded": False, "version": "va",
            })

        # 1. Slow WAN (150ms RTT): 4 turns reuse 1 TCP connection!
        state["rtt_ms"] = 150
        t0 = time.perf_counter()
        for i in range(4):
            sess = ask.create_session(owner, m["id"], durable=True)
            req = AskRequest(session_id=sess["session_id"], question=f"星桥切流阈值是多少？({i})", scope_meeting_id=m["id"])
            with patch.object(ask, "_selected_config", return_value=cfg_a):
                resp = ask.ask(owner, None, req, any_scope=True)
            self.assertEqual(resp["status"], "answered")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(state["requests"], 4)
        self.assertEqual(state["accepts"], 1, "Expected 1 pooled TCP connection across 4 turns")
        # Without pooling, 4 turns * (300ms handshake + 150ms RTT) >= 1800ms; with pooling ~900ms!
        self.assertLess(elapsed_ms, 1500.0)

        # 2. Distinct api_key uses distinct pool key (never cross-reuses credential pool)
        pool_a = ask._pooled_sessions(cfg_a)
        pool_b = ask._pooled_sessions(cfg_b)
        self.assertIsNot(pool_a, pool_b)

        # 3. Mid-flight disconnect -> clean LiveError(502), then next turn reconnects and succeeds
        state["rtt_ms"] = 0
        state["drop_next"] = True
        sess_drop = ask.create_session(owner, m["id"], durable=True)
        with patch.object(ask, "_selected_config", return_value=cfg_a):
            with self.assertRaises(LiveError) as dropped:
                ask.ask(
                    owner, None,
                    AskRequest(session_id=sess_drop["session_id"], question="星桥切流阈值？", scope_meeting_id=m["id"]),
                    any_scope=True,
                )
        self.assertEqual(dropped.exception.status, 502)

        sess_ok = ask.create_session(owner, m["id"], durable=True)
        with patch.object(ask, "_selected_config", return_value=cfg_a):
            resp_ok = ask.ask(
                owner, None,
                AskRequest(session_id=sess_ok["session_id"], question="星桥切流阈值？", scope_meeting_id=m["id"]),
                any_scope=True,
            )
        self.assertEqual(resp_ok["status"], "answered")
        self.assertGreaterEqual(state["accepts"], 2)

        # 4. close() retires all pools cleanly
        ask.close()
        self.assertTrue(pool_a.retired)
        self.assertTrue(pool_b.retired)

    def test_evidence_two_phase_fts_pooled_read_and_huge_account_recall(self):
        store, wb, _settings, ask, owner = self._build_env("ev.sqlite3")
        ev = MeetingAskEvidence(wb)
        base_ts = datetime(2026, 6, 1, 10, 0).timestamp()
        mids = []
        with store.transaction() as db:
            for i in range(240):
                mid = f"wb-ev-{i:04d}"
                mids.append(mid)
                if i == 15:
                    title = "1126 星澜大模型"
                elif i == 18:
                    title = "1129 星澜模型"
                else:
                    title = f"常规例会{i:04d}"
                store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": owner["project_id"], "title": title,
                    "state": "ended" if i < 239 else "active", "mode": "work", "data_scope": "synthetic",
                    "created_at": base_ts + i * 3600, "updated_at": base_ts + i * 3600,
                    "coordinator_state": "idle", "recordings": [], "permissions": {},
                })
                seg_rows = []
                for s in range(20):
                    sid = f"s-{s:02d}"
                    key = f"{mid}:{sid}"
                    if i == 15 and s == 3:
                        text = "在整个模型后训练过程中，先做评测框架再按方式落地。"
                    elif i == 18 and s == 4:
                        text = "采用双阶段微调方式提升星澜模型专业度。"
                    elif i == 220 and s == 5:
                        # Newer meeting ALSO mentions 星河验收 to test mid-filter-before-LIMIT!
                        text = "最新批次星河验收指标已更新为九十九点九。"
                    elif i == 10 and s == 2:
                        text = "早期星河验收指标按连续运行二十四小时执行。"
                    else:
                        text = f"第{i}场第{s}段常规项目讨论，涉及模型方式方案与验收安排。"
                    seg = {
                        "meeting_id": mid, "segment_id": sid, "revision": 1, "event_seq": s + 1,
                        "type": "transcript.final", "text": text,
                        "audio_start_ms": s * 1000, "audio_end_ms": s * 1000 + 800, "source": "file",
                    }
                    seg_rows.append(("wb_segment", key, json.dumps(seg, ensure_ascii=False, separators=(",", ":"))))
                db.executemany("INSERT INTO records VALUES (?,?,?)", seg_rows)
                db.execute("DELETE FROM wb_segment_fts_state WHERE id >= ? AND id < ?", (mid + ":", mid + ";"))
                db.executemany("INSERT INTO wb_segment_fts_state(id, dirty) VALUES (?,?)", [(k, 0) for _, k, _ in seg_rows])
                db.executemany(
                    "INSERT INTO wb_segment_fts(rowid, seg_key, mid, tokens) "
                    "SELECT rowid, ?, ?, ? FROM wb_segment_fts_state WHERE id=?",
                    [(k, mid, fts_segment_tokens(json.loads(raw)["text"]), k) for _, k, raw in seg_rows],
                )

        # 1. Verify pooled read_transaction reuse (same pooled SQLite connection id across calls)
        with store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-512")
            pooled_conn_id = id(db)
        with ev._read() as db:
            self.assertEqual(id(db), pooled_conn_id)
        _title_pattern.cache_clear()
        res1, _ = ev.global_candidates(owner, "星澜大模型后训练的方式定成什么了？")
        res2, _ = ev.global_candidates(owner, "星澜大模型后训练的方式定成什么了？")
        self.assertGreater(_title_pattern.cache_info().hits, 0)
        self.assertEqual(res1, res2)
        matched_ids = [m["meeting_id"] for m in res1]
        # Both split-evidence sibling meetings recovered!
        self.assertIn(mids[15], matched_ids)
        self.assertIn(mids[18], matched_ids)

        # 2. Exact parity against linear scan for multi-term and split-evidence queries
        for q in (
            "星澜大模型后训练的方式定成什么了？",
            "最新批次星河验收指标是多少？",
        ):
            fts_res = ev.global_candidates(owner, q)
            with patch.object(ev, "_prefilter_fts_hits", return_value=None):
                linear_res = ev.global_candidates(owner, q)
            self.assertEqual(fts_res, linear_res, q)

        # 3. Older origin candidates() must NOT be drowned out by newer meetings matching the same keyword
        older_origin = mids[20]
        cands = ev.candidates(owner, older_origin, "上次星河验收指标怎么定的？")
        self.assertEqual([c["meeting_id"] for c in cands], [mids[10]])

        # 4. Bounded SQL count on huge account (both user queries and total SQLite internal traces)
        user_sql = 0
        total_traces = 0

        def trace(sql):
            nonlocal user_sql, total_traces
            total_traces += 1
            if not sql.lstrip().startswith("--"):
                user_sql += 1

        with store._pool_lock:
            for c in (*store._read_pool, *store._write_pool):
                c.set_trace_callback(trace)
        try:
            ev.global_candidates(owner, "星澜大模型后训练的方式定成什么了？")
        finally:
            with store._pool_lock:
                for c in (*store._read_pool, *store._write_pool):
                    c.set_trace_callback(None)
        self.assertLessEqual(user_sql, 25, f"Expected <=25 user SQL queries, got {user_sql}")
        self.assertLessEqual(total_traces, 250, f"Expected <=250 total SQLite traces, got {total_traces}")


if __name__ == "__main__":
    unittest.main()
