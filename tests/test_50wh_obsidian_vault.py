"""50WH regression, security-parity, N-1->N migration, and harsh-condition tests for Obsidian vault runtime.

All fixtures are 100% synthetic and isolated under /tmp. No real user vaults or network calls.
"""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g
from live.minutes_restore import install
from live.minutes_service import init
from live.obsidian_api import register_obsidian
from live.obsidian_files import MAX_NOTE, VaultFS, exclusive_move, volume_uuid
from live.obsidian_index import (
    LocalIndex,
    _merge_tokens,
    _stem_tokens,
    _tokens_from_normalized,
    normalized,
    token_list,
)
from live.obsidian_knowledge import (
    Knowledge,
    _build_compare_index,
    canonical,
    semantics,
)
from live.obsidian_monitor import Signals
from live.obsidian_query import VaultQuery
from live.obsidian_render import opaque
from live.obsidian_vault import ART, GRANT, KNOW, scoped, tags
from live.store import LiveError, LiveStore
from live.workbench import Workbench


class Obsidian50WHTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-obsidian-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = LiveStore(self.root / "state" / "test.sqlite")
        self.store.seed(fixture=True)
        self.addCleanup(self.store.close)
        self.p = self.store.authenticate("fixture-owner-0")
        self.wb = Workbench(self.store, self.root / "output")
        self.app = Flask("test-50wh-obsidian")
        self.app.config.update(TESTING=True)

        @self.app.before_request
        def _inject_member():
            g.member = self.p

        install(self.app, self.wb, init)
        self.proj_map = {}
        self.service = register_obsidian(
            self.app, self.wb, lambda _p, mid, **_kw: self.proj_map.get(mid)
        )
        self.addCleanup(self.service.close)

    def _make_vault(self, name="vault", *, enable_export=False, read_folders=None, purposes=None):
        vroot = self.root / name
        vroot.mkdir(parents=True, exist_ok=True)
        (vroot / ".obsidian").mkdir(exist_ok=True)
        (vroot / "Vera").mkdir(exist_ok=True)
        (vroot / "Notes").mkdir(exist_ok=True)
        v = self.service.select(self.p, str(vroot))
        cfg = {"expected_epoch": v["epoch"]}
        if enable_export:
            cfg.update(
                enabled=True,
                outputs=["minutes", "personal", "knowledge"],
                folder="Vera",
                ack_local_visibility=True,
            )
        if read_folders is not None:
            cfg["read_folders"] = read_folders
        if purposes is not None:
            cfg["purposes"] = purposes
        if len(cfg) > 1:
            v = self.service.configure(self.p, v["id"], cfg)
        return v["id"], vroot, v

    def _seed_meeting(self, mid, title="Synthetic Meeting", proj=None):
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_meeting",
                mid,
                {
                    "id": mid,
                    "project_id": self.p["project_id"],
                    "owner": self.p["id"],
                    "title": title,
                    "state": "ended",
                    "created_at": time.time() - 3600,
                    "ended_at": time.time() - 1800,
                },
            )
        if proj is not None:
            self.proj_map[mid] = proj

    # ------------------------------------------------------------------
    # Target 1: Indexed scoped(meeting_id=...), _export_one, N-1 -> N
    # ------------------------------------------------------------------
    def test_scoped_meeting_id_hits_index_and_export_one_preserves_contracts(self):
        vid, _, v = self._make_vault("t1_vault", enable_export=True)
        mid = "m-target-idx"
        proj = {
            "complete": True,
            "revision": 3,
            "title": "Indexed Export Meeting",
            "sections": {
                "decisions": [{"id": "d1", "text": "Adopt indexed lookup", "source_refs": []}],
                "actions": [{"id": "a1", "text": "Verify anchor uniqueness", "owner": "Owner", "source_refs": []}],
                "personal": [{"id": "a1", "text": "Verify anchor uniqueness", "owner": "Owner", "source_refs": []}],
            },
        }
        self._seed_meeting(mid, "Indexed Export Meeting", proj)

        # Seed 500 legacy N-1 format ART rows across 250 other meetings.
        with self.store.transaction() as db:
            for i in range(500):
                other_mid = f"m-other-{i // 2:03d}"
                kind = "minutes" if i % 2 == 0 else "personal"
                rid = opaque(vid, other_mid, kind, i)
                self.store._put(
                    db,
                    ART,
                    rid,
                    {
                        **tags(self.p),
                        "id": rid,
                        "meeting_id": other_mid,
                        "vault_id": vid,
                        "series": opaque(vid, other_mid, kind, None),
                        "kind": kind,
                        "epoch": v["epoch"],
                        "clock": "2026-12-01T00:00:00+00:00",
                        "rev": 1,
                        "state": "written",
                        "phase": "verified",
                        "source_revision": 1,
                        "path": f"Vera/old_{i:04d}.md",
                        "hash": "a" * 64,
                        "semantic": "b" * 64,
                        "anchors": {},
                        "sources": {},
                        "line_hashes": [],
                    },
                )

        # Verify EXPLAIN QUERY PLAN uses idx_records_meeting_id.
        with self.store.read_transaction(fenced=True) as db:
            plan = [
                tuple(row)
                for row in db.execute(
                    "EXPLAIN QUERY PLAN SELECT data FROM records WHERE kind=? "
                    "AND json_extract(data,'$.project_id')=? "
                    "AND json_extract(data,'$.owner')=? "
                    "AND json_extract(data,'$.vault_id')=? "
                    "AND json_extract(data, '$.meeting_id')=?",
                    (ART, self.p["project_id"], self.p["id"], vid, mid),
                )
            ]
            plan_text = " ".join(str(x) for x in plan)
            self.assertIn("idx_records_meeting_id", plan_text)

            # Parity check: scoped(meeting_id=...) matches Python filter exactly.
            sample_mid = "m-other-042"
            via_index = scoped(db, ART, self.p, vid, meeting_id=sample_mid)
            via_full = [r for r in scoped(db, ART, self.p, vid) if r["meeting_id"] == sample_mid]
            self.assertEqual(
                sorted(r["id"] for r in via_index),
                sorted(r["id"] for r in via_full),
            )
            self.assertEqual(len(via_index), 2)

        # Export minutes and then personal for the same meeting; personal must reference
        # the existing task anchor without conflicting, and rev must increment on revision bump.
        res_min = self.service._export_one(self.p, mid, vid, "minutes", proj, None, "publish", False)
        self.assertEqual(res_min["state"], "written")
        self.assertEqual(res_min["rev"], 1)

        res_per = self.service._export_one(self.p, mid, vid, "personal", proj, None, "publish", False)
        self.assertEqual(res_per["state"], "written")
        self.assertEqual(res_per["rev"], 1)

        # GET /live/v2/meetings/<mid>/exports returns only target meeting's 2 exports.
        client = self.app.test_client()
        resp = client.get(f"/live/v2/meetings/{mid}/exports")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json["items"]), 2)
        self.assertTrue(all(x["vault_id"] == vid for x in resp.json["items"]))

    def test_export_one_cross_meeting_knowledge_series_preserves_rev_increment(self):
        vid, _, _ = self._make_vault("t1_know_vault", enable_export=True)
        fact = {
            "id": "k1",
            "kind": "definition",
            "topic": "合成标准术语",
            "text": "该术语表示合成测试口径。",
            "fields": {"scope": "研发阶段"},
            "source_refs": [{"segment_id": "seg1", "revision": 1}],
        }
        proj_a = {"complete": True, "revision": 1, "title": "会议A", "sections": {"definitions": [fact]}}
        proj_b = {"complete": True, "revision": 1, "title": "会议B", "sections": {"definitions": [fact]}}
        self._seed_meeting("m-ka", "会议A", proj_a)
        self._seed_meeting("m-kb", "会议B", proj_b)

        eng = Knowledge(self.service)
        out_a = eng.decide(self.p, "m-ka", vid, "k1", {"action": "accept", "expected_revision": 1})
        self.assertEqual(out_a["artifact"]["rev"], 1)
        out_b = eng.decide(self.p, "m-kb", vid, "k1", {"action": "accept", "expected_revision": 1})
        # Cross-meeting same knowledge group MUST increment rev to 2 (not overwrite rev 1!).
        self.assertEqual(out_b["artifact"]["rev"], 2)
        self.assertEqual(out_b["source_count"], 2)

    # ------------------------------------------------------------------
    # Target 2: Knowledge.compare() exact parity (indexed vs standalone)
    # ------------------------------------------------------------------
    def test_knowledge_compare_indexed_exact_parity_with_standalone(self):
        v = {"id": "vid-cmp", "epoch": 4, "knowledge_modes": {"method": "confirm", "definition": "auto"}}
        p = self.p
        mid = "m-now"
        existing = []
        active = []

        def make_fact(fid, typ, title, body, scope, *, reason="默认原因", steps=None, cond=None):
            f = {
                "id": fid,
                "type": typ,
                "title": title,
                "body": body,
                "scope": scope,
                "limitation": None,
                "reason": reason,
                "steps": steps,
                "condition": cond,
                "exclusion": None,
                "eligible": True,
                "source_refs": [{"segment_id": "s1", "revision": 1}],
                "external_sources": [],
            }
            f["source_hash"] = opaque(f)
            return f

        # 1) Exact match in current meeting
        f_exact = make_fact("f-exact", "definition", "ＡＢＣ 概念", "定义正文A", "全项目")
        r_exact = {
            "id": "k-exact",
            "meeting_id": mid,
            "fact_id": f_exact["id"],
            "source_hash": f_exact["source_hash"],
            "meaning": semantics(f_exact),
            "type": f_exact["type"],
            "scope": f_exact["scope"],
            "topic": f_exact["title"],
            "body": f_exact["body"],
            "state": "accepted",
        }
        existing.append(r_exact)
        active.append((r_exact, f_exact, "当前会议"))

        # 2) Active conflict + different_scope + same with Unicode NFKC variants
        f_conf = make_fact("f-hist-1", "definition", "abc  概念", "旧定义正文", "全项目")
        r_conf = {
            "id": "k-hist-1",
            "meeting_id": "m-old-1",
            "fact_id": f_conf["id"],
            "source_hash": f_conf["source_hash"],
            "meaning": semantics(f_conf),
            "type": f_conf["type"],
            "scope": f_conf["scope"],
            "topic": f_conf["title"],
            "body": f_conf["body"],
            "state": "accepted",
        }
        f_diff = make_fact("f-hist-2", "definition", "ABC 概念", "定义正文A", "仅测试环境")
        r_diff = {
            "id": "k-hist-2",
            "meeting_id": "m-old-2",
            "fact_id": f_diff["id"],
            "source_hash": f_diff["source_hash"],
            "meaning": semantics(f_diff),
            "type": f_diff["type"],
            "scope": f_diff["scope"],
            "topic": f_diff["title"],
            "body": f_diff["body"],
            "state": "accepted",
        }
        existing.extend([r_conf, r_diff])
        active.extend([(r_conf, f_conf, "旧会议1"), (r_diff, f_diff, "旧会议2")])

        # 3) Invalidated prior accepted fact in current meeting (in existing, NOT in active)
        f_stale_old = make_fact("f-revised", "method", "发布流程", "旧步骤", "生产环境", steps=["A"], cond="条件1")
        r_stale_old = {
            "id": "k-stale-old",
            "meeting_id": mid,
            "fact_id": "f-revised",
            "source_hash": f_stale_old["source_hash"],
            "meaning": semantics(f_stale_old),
            "type": "method",
            "scope": "生产环境",
            "topic": "发布流程",
            "body": "旧步骤",
            "state": "accepted",
        }
        existing.append(r_stale_old)

        # 4) 500 unrelated filler active rows
        for i in range(500):
            fi = make_fact(f"f-fill-{i}", "definition", f"无关主题_{i}", f"正文{i}", "通用")
            ri = {
                "id": f"k-fill-{i}",
                "meeting_id": f"m-fill-{i // 10}",
                "fact_id": fi["id"],
                "source_hash": fi["source_hash"],
                "meaning": semantics(fi),
                "type": fi["type"],
                "scope": fi["scope"],
                "topic": fi["title"],
                "body": fi["body"],
                "state": "accepted",
            }
            existing.append(ri)
            active.append((ri, fi, f"填充会议{i // 10}"))

        candidates = [
            f_exact,
            make_fact("f-new-hit", "definition", "abc 概念", "定义正文A", "全项目"),
            make_fact("f-revised", "method", "发布流程", "新步骤", "生产环境", steps=["A", "B"], cond="条件1"),
            make_fact("f-brand-new", "method", "全新方法", "新方法正文", "试点", steps=["1"], cond="前提"),
        ]

        eng = Knowledge(self.service)
        idx = _build_compare_index(existing, active)
        for item in candidates:
            standalone = eng.compare(p, v, mid, item, existing, active)
            indexed = eng.compare(p, v, mid, item, existing, active, _index=idx)
            self.assertEqual(standalone, indexed)

        # Verify canonical NFKC parity on ASCII & full-width strings.
        self.assertEqual(canonical("ＡＢＣ  123"), canonical("abc 123"))

    # ------------------------------------------------------------------
    # Target 3: VaultFS security invariants & cached ctypes helpers
    # ------------------------------------------------------------------
    def test_vaultfs_walk_md_stamps_security_invariants(self):
        vroot = self.root / "sec_vault"
        vroot.mkdir()
        (vroot / ".obsidian").mkdir()
        notes = vroot / "Notes"
        notes.mkdir()
        outside = self.root / "outside_secret"
        outside.mkdir()
        outside_file = outside / "secret.md"
        outside_file.write_text("机密外泄内容", encoding="utf-8")

        # Valid regular note
        good = notes / "valid.md"
        good.write_text("正常合法笔记内容", encoding="utf-8")

        # 1. Symlinked file inside vault -> MUST be rejected
        (notes / "link_file.md").symlink_to(outside_file)

        # 2. Symlinked directory pointing outside vault -> MUST be rejected
        (notes / "link_dir").symlink_to(outside, target_is_directory=True)

        # 3. Hardlinked file (st_nlink == 2) -> MUST be rejected
        hl_src = notes / "hardlinked.md"
        hl_src.write_text("硬链接测试内容", encoding="utf-8")
        os.link(hl_src, outside / "hardlinked_alias.md")

        # 4. Hidden file & invalid trailing-space filename -> MUST be rejected
        (notes / ".hidden.md").write_text("隐藏文件", encoding="utf-8")
        (notes / "bad_space.md ").write_text("非法空格", encoding="utf-8")

        # 5. Oversized file (> MAX_NOTE) -> MUST be skipped
        huge = notes / "oversized.md"
        with open(huge, "wb") as f:
            f.truncate(MAX_NOTE + 1)

        fs = VaultFS(vroot, VaultFS.identify(vroot))
        found = dict(fs.walk_md_stamps(["Notes"]))
        self.assertEqual(set(found.keys()), {"Notes/valid.md"})
        self.assertEqual(found["Notes/valid.md"], fs.file_stamp("Notes/valid.md"))

        # Verify LocalIndex.refresh evicts a previously indexed file if it becomes hardlinked!
        idx = LocalIndex()
        self.addCleanup(idx.close)
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)
        self.assertEqual(set(idx.stamps.keys()), {"Notes/valid.md"})

        os.link(good, outside / "valid_hardlink.md")
        idx.next_refresh = 0
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)
        self.assertEqual(set(idx.stamps.keys()), set())
        self.assertEqual(idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0], 0)

        # 6. Nested .obsidian boundary inside authorized folder -> MUST raise LiveError(409)
        nested = notes / "sub_vault"
        nested.mkdir()
        (nested / ".obsidian").mkdir()
        (nested / "inner.md").write_text("嵌套库内容", encoding="utf-8")
        with self.assertRaises(LiveError) as ctx:
            list(fs.walk_md_stamps(["Notes"]))
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("另一 Obsidian 库", str(ctx.exception))

    def test_cached_ctypes_exclusive_move_and_volume_uuid(self):
        vdir = self.root / "ctypes_test"
        vdir.mkdir()
        fd = os.open(vdir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            u1 = volume_uuid(fd)
            u2 = volume_uuid(fd)
            self.assertEqual(u1, u2)
            if os.uname().sysname == "Darwin":
                self.assertIsNotNone(u1)
                self.assertEqual(len(u1), 32)

            (vdir / "src1.tmp").write_text("one", encoding="utf-8")
            exclusive_move(fd, "src1.tmp", "dst.md")
            self.assertEqual((vdir / "dst.md").read_text(encoding="utf-8"), "one")

            (vdir / "src2.tmp").write_text("two", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                exclusive_move(fd, "src2.tmp", "dst.md")
            self.assertEqual((vdir / "dst.md").read_text(encoding="utf-8"), "one")
        finally:
            os.close(fd)

    # ------------------------------------------------------------------
    # Target 4: Gated authorize() + Mid-Scan Revocation & External Tamper
    # ------------------------------------------------------------------
    def test_mid_scan_revocation_aborts_immediately_via_write_version(self):
        vid, vroot, v = self._make_vault("revoke_vault", read_folders=["Notes"], purposes=["ask"])
        self.service.index_monitor.close()
        notes = vroot / "Notes"
        for i in range(40):
            (notes / f"doc_{i:03d}.md").write_text(f"机密笔记内容编号 REVOKEDOC{i:03d}\n", encoding="utf-8")

        self.service.index_monitor.closed = False
        self.service.index_monitor.jobs = {vid: (self.p, v["epoch"])}
        self.service.index_monitor.generation += 1

        orig_read = VaultFS.read
        reads = []

        def revoke_on_fifth(fs_self, rel, *args, **kw):
            reads.append(rel)
            data = orig_read(fs_self, rel, *args, **kw)
            if len(reads) == 5:
                # Revoke grant in SQLite (bumps store.write_version immediately!)
                with self.store.transaction() as db:
                    rec = self.store._get(db, GRANT, vid)
                    rec["paused"] = True
                    rec["epoch"] += 1
                    self.store._put(db, GRANT, vid, rec)
            return data

        sig = Signals(listen=False)
        self.addCleanup(sig.close)
        with patch.object(VaultFS, "read", revoke_on_fifth):
            with self.assertRaises(LiveError) as ctx:
                self.service.index_monitor.cycle(
                    self.service, vid, self.p, v["epoch"], sig, 32
                )
        self.assertEqual(ctx.exception.status, 403)
        # Must abort immediately on the 5th file's post-read authorize(), NOT continue through all 40!
        self.assertEqual(len(reads), 5)
        idx = self.service.indexes.get(vid, v["epoch"])
        self.assertEqual(idx.stamps, {})
        self.assertEqual(idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0], 0)

    def test_mid_scan_external_db_tamper_caught_before_commit(self):
        """Even if an external process mutates SQLite without bumping in-process write_version,
        the mandatory strict authorize() before commit() catches it and rolls back."""
        vid, vroot, v = self._make_vault("tamper_vault", read_folders=["Notes"], purposes=["ask"])
        self.service.index_monitor.close()
        notes = vroot / "Notes"
        for i in range(10):
            (notes / f"doc_{i:02d}.md").write_text(f"内容 TAMPER{i:02d}\n", encoding="utf-8")

        self.service.index_monitor.closed = False
        self.service.index_monitor.jobs = {vid: (self.p, v["epoch"])}
        self.service.index_monitor.generation += 1

        orig_read = VaultFS.read
        seen_reads = 0

        def tamper_externally(fs_self, rel, *args, **kw):
            nonlocal seen_reads
            seen_reads += 1
            data = orig_read(fs_self, rel, *args, **kw)
            if seen_reads == 3:
                # External connection pauses grant WITHOUT bumping self.store.write_version!
                ext = sqlite3.connect(self.store.path)
                try:
                    raw = ext.execute(
                        "SELECT data FROM records WHERE kind=? AND id=?", (GRANT, vid)
                    ).fetchone()[0]
                    obj = json.loads(raw)
                    obj["paused"] = True
                    obj["epoch"] += 1
                    ext.execute(
                        "UPDATE records SET data=? WHERE kind=? AND id=?",
                        (json.dumps(obj), GRANT, vid),
                    )
                    ext.commit()
                finally:
                    ext.close()
            return data

        sig = Signals(listen=False)
        self.addCleanup(sig.close)
        with patch.object(VaultFS, "read", tamper_externally):
            with self.assertRaises(LiveError) as ctx:
                self.service.index_monitor.cycle(
                    self.service, vid, self.p, v["epoch"], sig, 32
                )
        # MinutesFence catches out-of-band SQLite mutation with 409 (or grant mismatch 403).
        self.assertIn(ctx.exception.status, (403, 409))
        idx = self.service.indexes.get(vid, v["epoch"])
        self.assertEqual(idx.stamps, {})
        self.assertEqual(idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0], 0)

    def test_vault_query_search_mid_scan_revocation_fts_and_fallback(self):
        for use_fallback in (False, True):
            with self.subTest(use_fallback=use_fallback):
                name = "q_revoke_fb" if use_fallback else "q_revoke_fts"
                vid, vroot, v = self._make_vault(name, read_folders=["Notes"], purposes=["ask"])
                self.service.index_monitor.close()
                notes = vroot / "Notes"
                for i in range(25):
                    (notes / f"qdoc_{i:02d}.md").write_text(
                        f"查询撤权测试词 QUERYREV{i:02d}\n", encoding="utf-8"
                    )

                orig_read = VaultFS.read
                reads = []

                def revoke_on_fourth(fs_self, rel, *args, **kw):
                    reads.append(rel)
                    data = orig_read(fs_self, rel, *args, **kw)
                    if len(reads) == 4:
                        with self.store.transaction() as db:
                            rec = self.store._get(db, GRANT, vid)
                            rec["epoch"] += 1
                            self.store._put(db, GRANT, vid, rec)
                    return data

                vq = VaultQuery(self.service)
                if use_fallback:
                    with (
                        patch.object(
                            self.service.indexes,
                            "get",
                            side_effect=sqlite3.OperationalError("no fts5"),
                        ),
                        patch.object(VaultFS, "read", revoke_on_fourth),
                    ):
                        with self.assertRaises(LiveError) as ctx:
                            vq.search(self.p, vid, "QUERYREV", "ask", True)
                else:
                    with patch.object(VaultFS, "read", revoke_on_fourth):
                        with self.assertRaises(LiveError) as ctx:
                            vq.search(self.p, vid, "QUERYREV", "ask", True)
                self.assertEqual(ctx.exception.status, 409)
                self.assertLessEqual(len(reads), 5)

    def test_noop_refresh_eliminates_per_file_read_transaction_storm(self):
        vid, vroot, v = self._make_vault("storm_vault", read_folders=["Notes"], purposes=["ask"])
        self.service.index_monitor.close()
        notes = vroot / "Notes"
        for i in range(600):
            (notes / f"n_{i:04d}.md").write_text(f"条目内容 STORM{i:04d}\n", encoding="utf-8")

        self.service.index_monitor.closed = False
        self.service.index_monitor.jobs = {vid: (self.p, v["epoch"])}
        self.service.index_monitor.generation += 1
        sig = Signals(listen=False)
        self.addCleanup(sig.close)

        # Warm index first
        self.service.index_monitor.cycle(self.service, vid, self.p, v["epoch"], sig, 32)

        # Count read_transaction() calls during NO-OP cycle on 600 files!
        orig_rt = self.store.read_transaction
        rt_count = 0

        def counting_rt(*args, **kwargs):
            nonlocal rt_count
            rt_count += 1
            return orig_rt(*args, **kwargs)

        with patch.object(self.store, "read_transaction", counting_rt):
            self.service.index_monitor.cycle(self.service, vid, self.p, v["epoch"], sig, 32)

        # Previously >1,200 read_transactions for 600 files; gated authorize should be <= 20!
        self.assertLessEqual(rt_count, 20)

    # ------------------------------------------------------------------
    # Target 5: LocalIndex token parity, burst edits, deletes & rollback
    # ------------------------------------------------------------------
    def test_token_hoisting_parity_and_burst_edit_delete_rollback(self):
        # Verify exact token parity across CJK, ASCII, full-width NFKC, and duplicate tokens.
        samples = [
            ("Notes/项目方案_v2.md", "区域甲要求试点现场复现 ABC123"),
            ("Notes/ＡＢＣ测试.md", "ＡＢＣ 测试 重复测试 123"),
            ("Notes/empty_body.md", "   "),
            ("Notes/only_latin.md", "alpha beta gamma delta"),
        ]
        for path, raw in samples:
            expected = " ".join(token_list(raw + " " + Path(path).stem))
            actual = _merge_tokens(
                _tokens_from_normalized(normalized(raw)), _stem_tokens(path)
            )
            self.assertEqual(actual, expected)

        # Burst edit (100 files) + delete (50 files) in a 300-file vault + rollback check
        vroot = self.root / "fts_vault"
        vroot.mkdir()
        (vroot / ".obsidian").mkdir()
        notes = vroot / "Notes"
        notes.mkdir()
        for i in range(300):
            (notes / f"f_{i:04d}.md").write_text(
                f"---\ntitle: Note {i}\n---\n原始行内容 OLDTOKEN{i:04d} 项目进度记录。\n第二行内容 LINE2_{i:04d}。\n",
                encoding="utf-8",
            )

        fs = VaultFS(vroot, VaultFS.identify(vroot))
        idx = LocalIndex()
        self.addCleanup(idx.close)
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)
        self.assertEqual(idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0], 600)

        # Modify 100 files + delete 50 files
        for i in range(100):
            (notes / f"f_{i:04d}.md").write_text(
                f"更新后内容 NEWTOKEN{i:04d} 复核结论。\n", encoding="utf-8"
            )
        for i in range(100, 150):
            (notes / f"f_{i:04d}.md").unlink()

        idx.next_refresh = 0
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)

        # Zero ghost hits for modified/deleted tokens!
        r_old = idx.page(fs, ["Notes"], set(), set(), lambda: None, "OLDTOKEN0042")
        self.assertEqual(r_old["results"], [])
        r_del = idx.page(fs, ["Notes"], set(), set(), lambda: None, "OLDTOKEN0120")
        self.assertEqual(r_del["results"], [])
        # Exact hit for updated token + surviving token!
        r_new = idx.page(fs, ["Notes"], set(), set(), lambda: None, "NEWTOKEN0042")
        self.assertEqual(len(r_new["results"]), 1)
        self.assertIn("NEWTOKEN0042", r_new["results"][0]["text"])
        r_alive = idx.page(fs, ["Notes"], set(), set(), lambda: None, "OLDTOKEN0250")
        self.assertEqual(len(r_alive["results"]), 1)

        # Verify rollback preserves exact state when mid-refresh error happens
        before_count = idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0]
        before_stamps = dict(idx.stamps)
        (notes / "f_0200.md").write_text("临时未提交内容 ROLLBACKTEST99\n", encoding="utf-8")

        calls = 0

        def fail_midway():
            nonlocal calls
            calls += 1
            if calls > 10:
                raise LiveError("模拟中途中断", 403)

        idx.next_refresh = 0
        with self.assertRaises(LiveError):
            idx.refresh(fs, ["Notes"], set(), set(), fail_midway)

        self.assertEqual(idx.stamps, before_stamps)
        self.assertEqual(
            idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0],
            before_count,
        )
        # Ensure uncommitted edit is NOT searchable after rollback
        self.assertEqual(
            idx.conn.execute(
                'SELECT count(*) FROM snippets_fts WHERE snippets_fts MATCH \'"wrollbacktest99"\''
            ).fetchone()[0],
            0,
        )

    # ------------------------------------------------------------------
    # Target 6: Non-blocking startup delay + immediate explicit search
    # ------------------------------------------------------------------
    def test_startup_initial_delay_nonblocking_and_immediate_search(self):
        vid, vroot, v = self._make_vault("delay_vault", read_folders=["Notes"], purposes=["ask"])
        (vroot / "Notes" / "hello.md").write_text("启动延迟测试内容 DELAYOK88\n", encoding="utf-8")
        self.service.index_monitor.close()

        # Re-open monitor with initial_delay=0.4s
        self.service.index_monitor.closed = False
        self.service.index_monitor.jobs = {}
        self.service.index_monitor.stats.clear()
        t0 = time.monotonic()
        self.service.index_monitor.refresh_registrations(initial_delay=0.4)
        # Immediate check: background cold scan has NOT run yet!
        time.sleep(0.05)
        self.assertEqual(self.service.index_monitor.stats["scans"], 0)

        # Explicit VaultQuery.search() STILL runs immediately without waiting for delay!
        vq = VaultQuery(self.service)
        res = vq.search(self.p, vid, "DELAYOK88", "ask", True)
        self.assertEqual(len(res["results"]), 1)
        self.assertLess(time.monotonic() - t0, 0.35)

        # Closing during delay exits promptly!
        t_close = time.monotonic()
        self.service.index_monitor.close()
        self.assertLess(time.monotonic() - t_close, 0.5)

    # ------------------------------------------------------------------
    # Harsh Conditions: Mid-flight file/dir disappearance, permission error,
    # huge vault + constrained memory budget
    # ------------------------------------------------------------------
    def test_harsh_mid_flight_disappearance_and_permission_error_recovery(self):
        vroot = self.root / "harsh_midflight"
        vroot.mkdir()
        (vroot / ".obsidian").mkdir()
        notes = vroot / "Notes"
        notes.mkdir()
        sub_vanish = notes / "vanish_dir"
        sub_vanish.mkdir()
        (sub_vanish / "gone.md").write_text("会消失的子目录笔记\n", encoding="utf-8")

        vanish_file = notes / "vanish_file.md"
        vanish_file.write_text("会消失的单篇笔记\n", encoding="utf-8")

        locked_file = notes / "locked.md"
        locked_file.write_text("权限受限笔记 LOCKED77\n", encoding="utf-8")
        locked_file.chmod(0o000)
        self.addCleanup(lambda: locked_file.chmod(0o600) if locked_file.exists() else None)

        surviving = notes / "survive.md"
        surviving.write_text("正常保留笔记 SURVIVE99\n", encoding="utf-8")

        fs = VaultFS(vroot, VaultFS.identify(vroot))
        idx = LocalIndex()
        self.addCleanup(idx.close)

        # Unlink vanish_file right before read() and remove vanish_dir right before entering it!
        orig_read = VaultFS.read

        def flaky_read(fs_self, rel, *args, **kw):
            if rel == "Notes/vanish_file.md" and vanish_file.exists():
                vanish_file.unlink()
            return orig_read(fs_self, rel, *args, **kw)

        orig_folder = VaultFS.folder

        def flaky_folder(fs_self, rel=None, *args, **kw):
            if rel == "Notes/vanish_dir" and sub_vanish.exists():
                (sub_vanish / "gone.md").unlink()
                sub_vanish.rmdir()
            return orig_folder(fs_self, rel, *args, **kw)

        with patch.object(VaultFS, "read", flaky_read), patch.object(VaultFS, "folder", flaky_folder):
            idx.refresh(fs, ["Notes"], set(), set(), lambda: None)

        # Surviving note indexed cleanly; vanished/locked skipped without crashing!
        self.assertIn("Notes/survive.md", idx.stamps)
        self.assertNotIn("Notes/vanish_file.md", idx.stamps)
        self.assertNotIn("Notes/locked.md", idx.stamps)

        # Restore permissions on locked_file -> recovery picks it up on next refresh!
        locked_file.chmod(0o600)
        idx.next_refresh = 0
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)
        res = idx.page(fs, ["Notes"], set(), set(), lambda: None, "LOCKED77")
        self.assertEqual(len(res["results"]), 1)

    def test_harsh_huge_vault_1000_files_and_constrained_memory(self):
        vroot = self.root / "huge_1000"
        vroot.mkdir()
        (vroot / ".obsidian").mkdir()
        notes = vroot / "Notes"
        notes.mkdir()
        for g in range(20):
            (notes / f"g{g:02d}").mkdir()
        for i in range(1000):
            lines = [f"第{l}条合成测试行内容 HUGEKEY{i:04d}_{l}。" for l in range(20)]
            (notes / f"g{i // 50:02d}" / f"note_{i:04d}.md").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )

        fs = VaultFS(vroot, VaultFS.identify(vroot))
        idx = LocalIndex()
        self.addCleanup(idx.close)
        idx.refresh(fs, ["Notes"], set(), set(), lambda: None)

        self.assertEqual(len(idx.stamps), 1000)
        self.assertEqual(idx.conn.execute("SELECT count(*) FROM snippets").fetchone()[0], 20000)

        # Constrained memory check: 20,000 Chinese FTS rows must stay compact (< 15 MB SQLite pages).
        pages = idx.conn.execute("PRAGMA page_count").fetchone()[0]
        psize = idx.conn.execute("PRAGMA page_size").fetchone()[0]
        mem_mb = pages * psize / (1024 * 1024)
        self.assertLess(mem_mb, 15.0)

        # NO-OP refresh on constrained/slow I/O device must perform ZERO VaultFS.read() calls!
        idx.next_refresh = 0
        with patch.object(VaultFS, "read", side_effect=AssertionError("NO-OP refresh must not read unchanged files")):
            idx.refresh(fs, ["Notes"], set(), set(), lambda: None)

        # Verify exact search hit
        out = idx.page(fs, ["Notes"], set(), set(), lambda: None, "HUGEKEY0777_10")
        self.assertEqual(len(out["results"]), 1)


if __name__ == "__main__":
    unittest.main()
