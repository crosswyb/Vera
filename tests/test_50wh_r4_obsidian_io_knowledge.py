"""50WH Round-4 tests for Obsidian I/O read(1) elimination, EntityIndex, Knowledge.active() fenced cache, and source_binding partial index.

All fixtures are 100% synthetic and strictly isolated under temporary directories.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from live.minutes_service import snapshot as minutes_snapshot
from live.obsidian_files import (
    FILE_FLAGS,
    VaultFS,
    components,
    fingerprint,
)
from live.obsidian_knowledge import (
    Knowledge,
    _KnowledgeActiveCache,
    derive,
    semantics,
)
from live.obsidian_query import (
    EntityIndexPool,
    VaultQuery,
    markdown_metadata,
    normalize,
)
from live.obsidian_render import opaque
from live.obsidian_vault import ART, KNOW, REL, tags
from live.store import LiveError, LiveStore
from live_api import create_app


def _legacy_read_header(fs: VaultFS, relative: str) -> bytes:
    """Exact pre-R4 unbuffered byte-by-byte read_header implementation for parity & baseline tests."""
    parts = components(relative)
    with fs.folder("/".join(parts[:-1]) or None) as directory:
        f = os.open(parts[-1], FILE_FLAGS, dir_fd=directory)
        with os.fdopen(f, "rb", buffering=0) as reader:
            first = reader.readline(32)
            clean = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
            if not clean.endswith(b"\n") or clean.rstrip(b" \t\r\n") != b"---":
                return b""
            head = bytearray(first)
            while len(head) < 8192:
                item = reader.readline(8192 - len(head))
                if not item:
                    return b""
                head.extend(item)
                if item.rstrip(b" \t\r\n") in (b"---", b"...") and (
                    item.endswith(b"\n") or reader.read(1) == b""
                ):
                    return bytes(head)
            return b""


def _legacy_walk_md(fs: VaultFS, folders):
    visited, seen = set(), set()
    pending = list(reversed(folders))
    while pending:
        rel = pending.pop()
        if rel in visited:
            continue
        visited.add(rel)
        with fs.folder(rel) as fd:
            with os.scandir(fd) as entries:
                for ent in entries:
                    if ent.name.startswith(".") or ent.is_symlink():
                        continue
                    if ent.is_dir(follow_symlinks=False):
                        pending.append(rel + "/" + ent.name)
                    elif ent.name.lower().endswith(".md") and ent.is_file(
                        follow_symlinks=False
                    ):
                        item = rel + "/" + ent.name
                        if item not in seen:
                            seen.add(item)
                            yield item


def _seed_knowledge_meetings(wb, owner, svc, vid, count: int, *, segs_per_meeting: int = 8):
    """Populate `count` synthetic ended meetings with valid minutes V2 projections and accepted KNOW rows."""
    now = time.time()
    with wb.store.transaction() as db:
        output_root = wb.store._get(db, "wb_storage", "default")["output_root"]
        for i in range(count):
            mid = f"m-r4-k-{i:03d}"
            m_obj = {
                "id": mid,
                "project_id": owner["project_id"],
                "owner": owner["id"],
                "title": f"合成知识会议 {i:03d}",
                "state": "ended",
                "data_scope": "synthetic",
                "created_at": now - 7200 + i,
                "ended_at": now - 3600 + i,
                "directory": mid,
                "output_root": output_root,
                "permissions": {"allow_model": True},
                "recordings": [],
                "capture_epochs": {},
                "base_files": {},
                "summary": {},
            }
            wb.store._put(db, "wb_meeting", mid, m_obj)
            for s in range(segs_per_meeting):
                seg_id = f"seg-{i:03d}-{s:02d}"
                seg_txt = f"合成原话内容 {i:03d} 第 {s} 段：确认标准定义与适用范围。"
                wb.store._put(
                    db,
                    "wb_segment",
                    f"{mid}:{seg_id}",
                    {
                        "id": seg_id,
                        "meeting_id": mid,
                        "type": "transcript.final",
                        "text": seg_txt,
                        "speaker": "主持人",
                        "revision": 1,
                        "capture_epoch": "ep1",
                        "source": "microphone",
                        "audio_start_ms": s * 1000,
                        "audio_end_ms": (s + 1) * 1000,
                        "received_at": now - 7000 + i + s,
                        "transcript_order": s + 1,
                        "event_seq": s + 1,
                        "retracted": False,
                        "transcript_disputed": False,
                    },
                )
            run_id = f"run-{i:03d}"
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (owner["project_id"], mid, run_id, 1),
            )
            _, _, inp_dig = minutes_snapshot(wb, db, m_obj)
            db.execute(
                "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
                (owner["project_id"], mid, run_id, inp_dig, json.dumps({"complete": True}), now),
            )
            seg0 = f"seg-{i:03d}-00"
            txt0 = f"合成原话内容 {i:03d} 第 0 段：确认标准定义与适用范围。"
            fact_obj = {
                "id": f"fact-{i:03d}",
                "kind": "definition",
                "topic": f"合成概念{i:03d}",
                "text": f"合成概念 {i:03d} 的标准定义说明。",
                "status": "stated",
                "roles": {},
                "field_sources": {},
                "emphasized": False,
                "mentions": 1,
                "fields": {"scope": f"适用阶段{i % 5}", "reason": "合成评审确认"},
                "source_refs": [
                    {
                        "segment_id": seg0,
                        "revision": 1,
                        "start": 0,
                        "end": len(txt0),
                        "quote": txt0,
                        "source": "microphone",
                        "start_ms": 0,
                        "end_ms": 1000,
                        "relation": "direct",
                        "epoch": "ep1",
                        "disputed": False,
                    }
                ],
            }
            db.execute(
                "INSERT INTO wb_minutes_fact(project,mid,run,id,ord,data) VALUES(?,?,?,?,?,?)",
                (
                    owner["project_id"],
                    mid,
                    run_id,
                    fact_obj["id"],
                    0,
                    json.dumps(fact_obj, ensure_ascii=False),
                ),
            )

    with wb.store.read_transaction(fenced=True) as db:
        vrec = svc.grant(db, owner, vid)
    know_rows = []
    for i in range(count):
        mid = f"m-r4-k-{i:03d}"
        derived = derive(svc._project_minutes(owner, mid, vrec))
        fact = derived[f"fact-{i:03d}"]
        assert fact["eligible"], fact
        rid = opaque(vid, mid, fact["id"], fact["source_hash"])
        know_rows.append(
            (
                rid,
                {
                    **tags(owner),
                    "id": rid,
                    "vault_id": vid,
                    "meeting_id": mid,
                    "source_hash": fact["source_hash"],
                    "meaning": semantics(fact),
                    "type": fact["type"],
                    "fact_id": fact["id"],
                    "scope": fact["scope"],
                    "topic": fact["title"],
                    "body": fact["body"],
                    "decision": "accept",
                    "state": "accepted",
                    "decided_at": now,
                    "review_token": "tok",
                    "target_ids": [],
                },
            )
        )
    with wb.store.transaction() as db:
        for rid, row in know_rows:
            wb.store._put(db, KNOW, rid, row)
    return know_rows


class ObsidianR4IOEntitiesKnowledgeTests(unittest.TestCase):
    def _make_app(self, root: Path, *, state_name: str = "state"):
        state_dir = root / state_name
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_dir = root / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        app = create_app(
            state_dir / "workbench.sqlite3",
            {
                "TESTING": False,
                "WORKBENCH_ROOT": out_dir,
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
                "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
            },
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        return app, wb

    # ------------------------------------------------------------------
    # Target 1A: read_header exact parity + read(1) syscall elimination
    # ------------------------------------------------------------------
    def test_read_header_exact_parity_boundaries_and_no_read1_storm(self):
        with tempfile.TemporaryDirectory(prefix="vera-r4-hdr-", dir="/tmp") as td:
            vroot = Path(td).resolve() / "vault"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()

            prefix = b"---\nvera_id: abc\npad: "
            pad_8189 = 8189 - len(prefix) - 1
            cases = {
                "empty.md": b"",
                "no_fm.md": b"# Plain Note\n" + b"body paragraph secret text\n" * 40,
                "opener_too_long.md": b"---" + (b" " * 30) + b"\na: 1\n---\nbody\n",
                "bom_crlf.md": b"\xef\xbb\xbf---  \t\r\naliases: ['A']\r\n... \r\nbody\r\n",
                "tiny_closed.md": b"---\n---\n",
                "eof_no_nl.md": b"---\na: 1\n---",
                "eof_dots_no_nl.md": b"---\na: 1\n...",
                "unclosed.md": b"---\na: 1\nb: 2\n",
                "non_utf8.md": b"---\nkey: \xff\xfe\xfd\n---\nbody\n",
                "exact_8192_eof_no_nl.md": prefix + (b"x" * pad_8189) + b"\n---",
                "exact_8189_truncated_fake.md": prefix + (b"x" * pad_8189) + b"\n---fake_key: 1\n---\nbody\n",
                "exact_8193_closing_nl.md": prefix + (b"x" * pad_8189) + b"\n---\n",
                "exact_8192_closing_nl.md": prefix + (b"x" * (pad_8189 - 1)) + b"\n---\nbody\n",
                "medium_fm.md": b"---\n" + b"alias_pad: " + (b"a" * 600) + b"\n---\nbody\n" * 20,
            }
            for fname, data in cases.items():
                (vroot / fname).write_bytes(data)

            fs = VaultFS(vroot, VaultFS.identify(vroot))
            for fname in cases:
                expected = _legacy_read_header(fs, fname)
                actual = fs.read_header(fname)
                self.assertEqual(actual, expected, f"Mismatch on {fname}")
                raw2, seal = fs.read_header_and_identity(fname)
                self.assertEqual(raw2, expected, f"read_header_and_identity mismatch on {fname}")
                self.assertEqual(seal, fs.entity_identity(fname))

            # Verify read(1) storm is eliminated AND non-frontmatter reads at most 32 bytes.
            orig_read = os.read
            calls = []

            def spy_read(fd, n):
                calls.append(n)
                return orig_read(fd, n)

            with patch("live.obsidian_files.os.read", side_effect=spy_read):
                self.assertEqual(fs.read_header("no_fm.md"), b"")
            self.assertEqual(calls, [32])

            calls.clear()
            with patch("live.obsidian_files.os.read", side_effect=spy_read):
                hdr = fs.read_header("medium_fm.md")
            self.assertTrue(hdr.endswith(b"---\n"))
            self.assertLessEqual(len(calls), 2, f"Expected <=2 os.read calls, got {calls}")
            self.assertNotIn(1, calls)

    # ------------------------------------------------------------------
    # Target 1B: 3,000-file entities() Before/After + Security & Freshness
    # ------------------------------------------------------------------
    def test_3000_note_vault_entities_speedup_freshness_and_security_regressions(self):
        with tempfile.TemporaryDirectory(prefix="vera-r4-3k-", dir="/tmp") as td:
            root = Path(td).resolve()
            _, wb = self._make_app(root)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            svc = wb.obsidian
            vq = VaultQuery(svc)

            vroot = root / "vault3k"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            ents = vroot / "Entities"
            ents.mkdir()
            for g in range(20):
                (ents / f"g{g:02d}").mkdir()
            for i in range(3000):
                (ents / f"g{i // 150:02d}" / f"Entity_{i:04d}.md").write_text(
                    f"---\naliases:\n  - 合成别名{i:04d}\n  - Alias_{i:04d}\n"
                    f"organization: 组织{i % 12}\ntype: 实体\n---\n合成正文 {i}\n" * 2,
                    encoding="utf-8",
                )

            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {"expected_epoch": v["epoch"], "match_folders": ["Entities"]},
            )
            vid = v["id"]
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
            fs = VaultFS(vrec["root"], vrec["identity"])

            # Baseline (legacy read(1) + per-file folder + entity_identity)
            target_q = "Alias_2500"
            t0 = time.perf_counter()
            match = normalize(target_q)
            legacy_found = []
            for path in _legacy_walk_md(fs, ["Entities"]):
                raw = _legacy_read_header(fs, path)
                seal = fs.entity_identity(path)
                meta = markdown_metadata(path, raw)
                if match in [
                    normalize(meta["name"]),
                    *(normalize(a) for a in meta["aliases"]),
                ]:
                    legacy_found.append(
                        {
                            **meta,
                            "path": path,
                            "match": "全名" if normalize(meta["name"]) == match else "别名",
                            "candidate": opaque(
                                vid, vrec["epoch"], path, fingerprint(raw), seal
                            ),
                        }
                    )
            t_before = time.perf_counter() - t0

            # Cold single-pass
            svc.entity_indexes.drop(vid)
            t0 = time.perf_counter()
            r_cold = vq.entities(owner, vid, target_q)
            t_cold = time.perf_counter() - t0
            self.assertEqual(r_cold["candidates"], legacy_found)
            self.assertFalse(r_cold["ambiguous"])

            # Incremental stat re-verify (must perform ZERO os.open on unchanged .md files)
            orig_open = os.open
            md_opens = []

            def spy_open(path, flags, *args, **kwargs):
                if isinstance(path, str) and path.lower().endswith(".md"):
                    md_opens.append(path)
                return orig_open(path, flags, *args, **kwargs)

            with patch("live.obsidian_files.os.open", side_effect=spy_open):
                t0 = time.perf_counter()
                r_stat = vq.entities(owner, vid, target_q)
                t_stat = time.perf_counter() - t0
            self.assertEqual(r_stat["candidates"], legacy_found)
            self.assertEqual(md_opens, [], "Unchanged .md files must not be re-opened on stat re-verify")

            # Hot inverted lookup
            idx = svc.entity_indexes.get(
                vid, vrec["root"], vrec["identity"], vrec["epoch"], vrec["match_folders"]
            )
            t0 = time.perf_counter()
            for _ in range(200):
                r_hot = idx.lookup(vid, vrec["epoch"], target_q)
            t_hot = (time.perf_counter() - t0) / 200
            self.assertEqual(r_hot, legacy_found)

            # Assert real measurable speedups across all 3 tiers
            self.assertGreater(t_before / t_cold, 2.0)
            self.assertGreater(t_before / t_stat, 10.0)
            self.assertGreater(t_before / t_hot, 1000.0)

            # Mutating returned candidate dicts must never corrupt cached EntityIndex
            r_stat["candidates"][0]["aliases"].append("POISONED")
            r_again = vq.entities(owner, vid, target_q)
            self.assertNotIn("POISONED", r_again["candidates"][0]["aliases"])

            # 1) External in-place edit: new alias visible & old alias removed immediately
            target_file = ents / "g16" / "Entity_2500.md"
            target_file.write_text(
                "---\naliases:\n  - 立即生效新别名\n---\nbody\n", encoding="utf-8"
            )
            self.assertEqual(vq.entities(owner, vid, target_q)["candidates"], [])
            r_new_alias = vq.entities(owner, vid, "立即生效新别名")
            self.assertEqual(len(r_new_alias["candidates"]), 1)
            self.assertEqual(r_new_alias["candidates"][0]["path"], "Entities/g16/Entity_2500.md")

            # 2) External in-place duplicate alias on another file -> immediately ambiguous!
            dup_file = ents / "g00" / "Entity_0001.md"
            dup_file.write_text(
                "---\naliases:\n  - 立即生效新别名\n---\nbody\n", encoding="utf-8"
            )
            r_dup = vq.entities(owner, vid, "立即生效新别名")
            self.assertEqual(len(r_dup["candidates"]), 2)
            self.assertTrue(r_dup["ambiguous"])

            # 3) External new file creation & deletion
            brand_new = ents / "g05" / "BrandNew.md"
            brand_new.write_text("---\naliases: [新增实体999]\n---\n", encoding="utf-8")
            self.assertEqual(len(vq.entities(owner, vid, "新增实体999")["candidates"]), 1)
            brand_new.unlink()
            self.assertEqual(vq.entities(owner, vid, "新增实体999")["candidates"], [])

            # 4) Hardlink (st_nlink > 1) -> immediately evicted!
            outside = root / "outside"
            outside.mkdir()
            os.link(dup_file, outside / "hardlink_alias.md")
            r_after_hl = vq.entities(owner, vid, "立即生效新别名")
            self.assertEqual(
                [c["path"] for c in r_after_hl["candidates"]],
                ["Entities/g16/Entity_2500.md"],
            )

            # 5) Symlink file pointing outside vault -> rejected & evicted!
            outside_note = outside / "secret.md"
            outside_note.write_text("---\naliases: [越权符号链接]\n---\n", encoding="utf-8")
            target_file.unlink()
            target_file.symlink_to(outside_note)
            self.assertEqual(vq.entities(owner, vid, "越权符号链接")["candidates"], [])
            self.assertEqual(vq.entities(owner, vid, "立即生效新别名")["candidates"], [])

            # 6) Subdir replaced with symlink pointing outside vault -> evicted & never traversed!
            g02 = ents / "g02"
            moved_g02 = outside / "moved_g02"
            shutil.move(str(g02), str(moved_g02))
            g02.symlink_to(moved_g02, target_is_directory=True)
            self.assertEqual(vq.entities(owner, vid, "Alias_0300")["candidates"], [])

            # 7) Nested .obsidian added -> fails closed 409!
            nested_marker = ents / "g03" / ".obsidian"
            nested_marker.mkdir()
            with self.assertRaises(LiveError) as ctx:
                vq.entities(owner, vid, "Alias_0450")
            self.assertEqual(ctx.exception.status, 409)
            nested_marker.rmdir()
            # Recovers cleanly once nested .obsidian removed
            self.assertEqual(len(vq.entities(owner, vid, "Alias_0450")["candidates"]), 1)

    def test_small_vault_kqueue_hot_hit_catches_inplace_hardlink_and_root_swap(self):
        with tempfile.TemporaryDirectory(prefix="vera-r4-kq-", dir="/tmp") as td:
            root = Path(td).resolve()
            _, wb = self._make_app(root)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            svc = wb.obsidian
            vq = VaultQuery(svc)

            vroot = root / "small_vault"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            ents = vroot / "People"
            ents.mkdir()
            for i in range(12):
                (ents / f"P_{i:02d}.md").write_text(
                    f"---\naliases: [人名_{i:02d}]\n---\nbody\n", encoding="utf-8"
                )
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner, v["id"], {"expected_epoch": v["epoch"], "match_folders": ["People"]}
            )
            vid = v["id"]

            # Run the real fallback on this fully watchable vault, including
            # platforms where the select module has no kqueue attribute.
            with patch("live.obsidian_query.select") as unavailable:
                unavailable.kqueue.side_effect = OSError(errno.EMFILE, "EMFILE")
                fallback = vq.entities(owner, vid, "人名_03")
                unavailable.kqueue.assert_called_once_with()
            self.assertEqual(len(fallback["candidates"]), 1)

            # Warm -> hot hit
            r1 = vq.entities(owner, vid, "人名_03")
            self.assertEqual(len(r1["candidates"]), 1)
            r2 = vq.entities(owner, vid, "人名_03")
            self.assertEqual(r2["candidates"], r1["candidates"])

            # In-place edit caught synchronously
            (ents / "P_03.md").write_text("---\naliases: [改名后_03]\n---\n", encoding="utf-8")
            self.assertEqual(vq.entities(owner, vid, "人名_03")["candidates"], [])
            self.assertEqual(len(vq.entities(owner, vid, "改名后_03")["candidates"]), 1)

            # Hardlink caught synchronously, and unlinking external hardlink recovers cleanly
            outside = root / "out_kq"
            outside.mkdir()
            hl_path = outside / "hl.md"
            os.link(ents / "P_03.md", hl_path)
            self.assertEqual(vq.entities(owner, vid, "改名后_03")["candidates"], [])
            hl_path.unlink()
            self.assertEqual(len(vq.entities(owner, vid, "改名后_03")["candidates"]), 1)

            # Vault root replaced with symlink -> fails closed 409!
            moved_root = root / "moved_small_vault"
            shutil.move(str(vroot), str(moved_root))
            vroot.symlink_to(moved_root, target_is_directory=True)
            with self.assertRaises(LiveError) as ctx:
                vq.entities(owner, vid, "人名_01")
            self.assertEqual(ctx.exception.status, 409)
            # A scan after eviction must report the same stale grant, even on
            # a platform where the previous request used the hot watch.
            svc.entity_indexes.drop(vid)
            with self.assertRaises(LiveError) as cold:
                vq.entities(owner, vid, "人名_01")
            self.assertEqual(cold.exception.status, 409)

    # ------------------------------------------------------------------
    # Target 2: Knowledge.active() fenced cache across 150 meetings
    # ------------------------------------------------------------------
    def test_knowledge_active_150_meetings_speedup_and_full_invalidation_matrix(self):
        with tempfile.TemporaryDirectory(prefix="vera-r4-know-", dir="/tmp") as td:
            root = Path(td).resolve()
            app, wb = self._make_app(root)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            svc = wb.obsidian

            vroot = root / "vault_k"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Vera").mkdir()
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {
                    "expected_epoch": v["epoch"],
                    "enabled": True,
                    "outputs": ["minutes", "knowledge"],
                    "ack_local_visibility": True,
                },
            )
            vid = v["id"]

            _seed_knowledge_meetings(wb, owner, svc, vid, 150, segs_per_meeting=8)
            kn = Knowledge(svc)

            # Cold baseline (both knowledge cache & minutes query cache cleared)
            svc._knowledge_active_cache.clear()
            if getattr(wb.store, "_minutes_query_cache", None) is not None:
                wb.store._minutes_query_cache.clear()
            t0 = time.perf_counter()
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_cold = kn.active(db, owner, vrec)
            t_cold = time.perf_counter() - t0
            self.assertEqual(len(act_cold), 150)

            # Cached readonly hit (used by list/decide/_projection) & public cloned hit
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                t0 = time.perf_counter()
                for _ in range(50):
                    act_ro = kn.active(db, owner, vrec, _readonly=True)
                t_ro = (time.perf_counter() - t0) / 50
                act_pub = kn.active(db, owner, vrec)

            self.assertEqual(act_ro, act_cold)
            self.assertEqual(act_pub, act_cold)
            self.assertGreater(t_cold / t_ro, 100.0)

            # Mutation isolation: mutating public active() output must NEVER poison cache
            act_pub[0][0]["topic"] = "MUTATED_TOPIC"
            act_pub[0][1]["source_refs"].append({"segment_id": "fake", "revision": 99})
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_check = kn.active(db, owner, vrec)
            self.assertNotEqual(act_check[0][0]["topic"], "MUTATED_TOPIC")
            self.assertEqual(len(act_check[0][1]["source_refs"]), 1)

            # Unfenced read_transaction MUST fail loudly with RuntimeError("fenced=True")
            with wb.store.read_transaction() as db_unfenced:
                with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                    kn.active(db_unfenced, owner, vrec)

            # 1) Single-meeting minutes fact edit + undo immediately invalidate/restore active() cache!
            h = {"Authorization": "Bearer fixture-owner-0"}
            c = app.test_client()
            edit_resp = c.post(
                "/live/v2/meetings/m-r4-k-005/minutes/events",
                headers=h,
                json={
                    "key": "ev-r4-edit-1",
                    "expected_revision": 1,
                    "fact_id": "fact-005",
                    "action": "confirm",
                    "field": "text",
                    "value": "已编辑修改后的新定义正文。",
                },
            )
            self.assertEqual(edit_resp.status_code, 200, edit_resp.data)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_after_edit = kn.active(db, owner, vrec)
            # m-r4-k-005 source_hash changed so old accepted row is no longer active -> 149!
            self.assertEqual(len(act_after_edit), 149)
            self.assertNotIn("m-r4-k-005", {r["meeting_id"] for r, _, _ in act_after_edit})

            undo_resp = c.post(
                "/live/v2/meetings/m-r4-k-005/minutes/events",
                headers=h,
                json={
                    "key": "ev-r4-undo-1",
                    "expected_revision": edit_resp.json["revision"],
                    "action": "undo",
                    "target_event": "ev-r4-edit-1",
                },
            )
            self.assertEqual(undo_resp.status_code, 200, undo_resp.data)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_after_undo = kn.active(db, owner, vrec)
            self.assertEqual(len(act_after_undo), 150)

            # Re-apply edit so remaining counts step 149 -> 148 -> 147 cleanly
            edit_resp2 = c.post(
                "/live/v2/meetings/m-r4-k-005/minutes/events",
                headers=h,
                json={
                    "key": "ev-r4-edit-2",
                    "expected_revision": undo_resp.json["revision"],
                    "fact_id": "fact-005",
                    "action": "confirm",
                    "field": "text",
                    "value": "再次编辑修改后的新定义正文。",
                },
            )
            self.assertEqual(edit_resp2.status_code, 200, edit_resp2.data)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                self.assertEqual(len(kn.active(db, owner, vrec)), 149)

            # 2) Vault exclude immediately drops meeting from active()
            svc.exclude(owner, "m-r4-k-006", vid, True)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_after_excl = kn.active(db, owner, vrec)
            self.assertEqual(len(act_after_excl), 148)
            self.assertNotIn("m-r4-k-006", {r["meeting_id"] for r, _, _ in act_after_excl})

            # 3) Out-of-process external SQLite commit (non-witness table: meeting title)
            #    MUST be detected immediately via sync_external_version() + PRAGMA data_version!
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                self.assertEqual(len(kn.active(db, owner, vrec)), 148)

            ext = sqlite3.connect(wb.store.path)
            try:
                row = ext.execute(
                    "SELECT data FROM records WHERE kind='wb_meeting' AND id='m-r4-k-007'"
                ).fetchone()
                self.assertIsNotNone(row)
                obj = json.loads(row[0])
                obj["title"] = "跨进程更新后的会议标题007"
                ext.execute(
                    "UPDATE records SET data=? WHERE kind='wb_meeting' AND id='m-r4-k-007'",
                    (json.dumps(obj, ensure_ascii=False),),
                )
                ext.commit()
            finally:
                ext.close()

            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                act_after_ext = kn.active(db, owner, vrec)
            self.assertEqual(len(act_after_ext), 148)
            titles_by_mid = {r["meeting_id"]: title for r, _, title in act_after_ext}
            self.assertEqual(titles_by_mid["m-r4-k-007"], "跨进程更新后的会议标题007")

            # 4) Witness tamper / rollback MUST fail closed 409 (never return cached active list!)
            fence = wb.store._minutes_restore_fence
            wfile = fence.authority / fence.file_name
            saved_witness = wfile.read_bytes()
            wfile.write_bytes((("a" * 64) + "\n").encode("ascii"))
            os.chmod(wfile, 0o600)
            try:
                with self.assertRaises(LiveError) as ctx:
                    kn.list(owner, "m-r4-k-000", vid)
                self.assertEqual(ctx.exception.status, 409)
            finally:
                wfile.write_bytes(saved_witness)
                os.chmod(wfile, 0o600)

            # 5) Recovers cleanly after witness restored; disabling knowledge mode returns []
            v_off = svc.configure(
                owner,
                vid,
                {
                    "expected_epoch": vrec["epoch"],
                    "knowledge_modes": {"definition": "off"},
                    "ack_local_visibility": True,
                },
            )
            with wb.store.read_transaction(fenced=True) as db:
                vrec_off = svc.grant(db, owner, vid)
                self.assertEqual(vrec_off["epoch"], v_off["epoch"])
                self.assertEqual(kn.active(db, owner, vrec_off), [])

            # 6) Unauthorized out-of-band SQLite tamper to protected wb_obsidian_knowledge MUST fail closed 409
            ext2 = sqlite3.connect(wb.store.path)
            try:
                krow = ext2.execute(
                    "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')='m-r4-k-008'",
                    (KNOW,),
                ).fetchone()
                self.assertIsNotNone(krow)
                kobj = json.loads(krow[1])
                kobj["state"] = "rejected"
                ext2.execute(
                    "UPDATE records SET data=? WHERE kind=? AND id=?",
                    (json.dumps(kobj, ensure_ascii=False), KNOW, krow[0]),
                )
                ext2.commit()
            finally:
                ext2.close()
            with self.assertRaises(LiveError) as ctx_tamper:
                with wb.store.read_transaction(fenced=True) as db:
                    kn.active(db, owner, vrec)
            self.assertEqual(ctx_tamper.exception.status, 409)

    # ------------------------------------------------------------------
    # Target 3: source_binding partial index + EXPLAIN QUERY PLAN + N-1 upgrade
    # ------------------------------------------------------------------
    def test_source_binding_partial_index_plan_upgrade_and_speedup(self):
        with tempfile.TemporaryDirectory(prefix="vera-r4-idx-", dir="/tmp") as td:
            root = Path(td).resolve()
            _, wb = self._make_app(root)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            svc = wb.obsidian
            vq = VaultQuery(svc)

            vroot = root / "vault_idx"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Entities").mkdir()
            (vroot / "Entities" / "Alpha.md").write_text(
                "---\naliases: [甲实体]\n---\nbody\n", encoding="utf-8"
            )
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner, v["id"], {"expected_epoch": v["epoch"], "match_folders": ["Entities"]}
            )
            vid = v["id"]

            # Seed 2 real meetings + 5,000 wb_obsidian_binding + 5,000 wb_obsidian_artifact rows
            now = time.time()
            with wb.store.transaction() as db:
                for mid in ("m-src", "m-dst"):
                    wb.store._put(
                        db,
                        "wb_meeting",
                        mid,
                        {
                            "id": mid,
                            "project_id": owner["project_id"],
                            "owner": owner["id"],
                            "title": f"绑定会议 {mid}",
                            "state": "ended",
                            "created_at": now - 3600,
                            "ended_at": now - 1800,
                        },
                    )
                for i in range(5000):
                    wb.store._put(
                        db,
                        REL,
                        f"b-{i:04d}",
                        {
                            **tags(owner),
                            "id": f"b-{i:04d}",
                            "vault_id": vid,
                            "meeting_id": f"m-fill-{i:04d}",
                            "path": "Entities/Alpha.md",
                            "entity": "Alpha",
                            "scope": "meeting",
                            "identity": [1, i],
                            "source_binding": f"src-{i // 2:04d}" if i % 5 == 0 else None,
                        },
                    )
                    wb.store._put(
                        db,
                        ART,
                        f"a-{i:04d}",
                        {
                            **tags(owner),
                            "id": f"a-{i:04d}",
                            "vault_id": vid,
                            "meeting_id": f"m-fill-{i:04d}",
                            "kind": "minutes",
                            "state": "written",
                            "path": f"Vera/m-{i:04d}.md",
                            "pad": "x" * 256,
                        },
                    )
                db.execute("ANALYZE")

            # 1) Verify EXPLAIN QUERY PLAN matches idx_obs_binding_source_binding (no COVERING hardcode!)
            with wb.store.read_transaction(fenced=True) as db:
                plan = db.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM records WHERE kind='wb_obsidian_binding' "
                    "AND json_extract(data,'$.vault_id')=? "
                    "AND json_extract(data,'$.source_binding')=? "
                    "AND json_extract(data,'$.source_binding') IS NOT NULL",
                    (vid, "src-0500"),
                ).fetchall()
            plan_text = " ".join(str(tuple(r)) for r in plan)
            self.assertIn("idx_obs_binding_source_binding", plan_text)

            # 2) End-to-end bind (reusable -> apply -> downgrade to meeting -> unbind)
            ent = vq.entities(owner, vid, "甲实体")
            cand = ent["candidates"][0]["candidate"]
            bound = vq.bind(
                owner,
                "m-src",
                vid,
                {
                    "query": "甲实体",
                    "candidate": cand,
                    "expected_epoch": ent["epoch"],
                    "scope": "reusable",
                },
            )
            from live.obsidian_relations import apply as apply_binding

            derived = apply_binding(svc, owner, "m-dst", vid, bound["id"], ent["epoch"])
            self.assertTrue(derived["active"])
            # Downgrading reusable -> meeting MUST delete derived row via indexed DELETE
            vq.bind(
                owner,
                "m-src",
                vid,
                {
                    "query": "甲实体",
                    "candidate": cand,
                    "expected_epoch": ent["epoch"],
                    "scope": "meeting",
                },
            )
            with wb.store.read_transaction(fenced=True) as db:
                leftover = db.execute(
                    "SELECT count(*) FROM records WHERE kind='wb_obsidian_binding' "
                    "AND json_extract(data,'$.vault_id')=? "
                    "AND json_extract(data,'$.source_binding')=?",
                    (vid, bound["id"]),
                ).fetchone()[0]
            self.assertEqual(leftover, 0)

            # Re-bind reusable, apply again, then unbind -> derived row deleted cleanly
            vq.bind(
                owner,
                "m-src",
                vid,
                {
                    "query": "甲实体",
                    "candidate": cand,
                    "expected_epoch": ent["epoch"],
                    "scope": "reusable",
                },
            )
            apply_binding(svc, owner, "m-dst", vid, bound["id"], ent["epoch"])
            vq.unbind(owner, "m-src", vid, bound["id"])
            with wb.store.read_transaction(fenced=True) as db:
                leftover2 = db.execute(
                    "SELECT count(*) FROM records WHERE kind='wb_obsidian_binding' "
                    "AND (id=? OR json_extract(data,'$.source_binding')=?)",
                    (bound["id"], bound["id"]),
                ).fetchone()[0]
            self.assertEqual(leftover2, 0)

            # 3) Measure indexed vs unindexed DELETE latency on standalone copy
            db_copy = root / "bench_copy.sqlite3"
            wb.store.close()
            shutil.copy2(root / "state" / "workbench.sqlite3", db_copy)
            conn = sqlite3.connect(db_copy)
            try:
                t0 = time.perf_counter()
                for k in range(50):
                    conn.execute(
                        "DELETE FROM records WHERE kind='wb_obsidian_binding' "
                        "AND json_extract(data,'$.vault_id')=? "
                        "AND json_extract(data,'$.source_binding')=? "
                        "AND json_extract(data,'$.source_binding') IS NOT NULL",
                        (vid, f"src-miss-{k:04d}"),
                    )
                t_after = (time.perf_counter() - t0) / 50

                conn.execute("DROP INDEX idx_obs_binding_source_binding")
                conn.commit()
                t0 = time.perf_counter()
                for k in range(50):
                    conn.execute(
                        "DELETE FROM records WHERE kind=? "
                        "AND json_extract(data,'$.source_binding')=? "
                        "AND json_extract(data,'$.vault_id')=?",
                        (REL, f"src-miss-{k:04d}", vid),
                    )
                t_before = (time.perf_counter() - t0) / 50
                self.assertGreater(t_before / t_after, 50.0)
            finally:
                conn.close()

            # 4) N-1 DB without idx_obs_binding_source_binding upgrades automatically on LiveStore open!
            upgraded = LiveStore(db_copy)
            try:
                with upgraded.read_transaction() as db:
                    names = {
                        r[0]
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='index'"
                        )
                    }
                self.assertIn("idx_obs_binding_source_binding", names)
            finally:
                upgraded.close()

    # ------------------------------------------------------------------
    # 4 Harsh Conditions: Constrained cache/EMFILE, Concurrency, Hostile FS
    # ------------------------------------------------------------------
    def test_harsh_constrained_lru_emfile_fallback_concurrency_and_hostile_fs(self):
        # Harsh A: Bounded LRU eviction on _KnowledgeActiveCache & EntityIndexPool
        kcache = _KnowledgeActiveCache(maxsize=2, max_bytes=4096)
        kcache.put("k1", [({"body": "a" * 100}, {"body": "b" * 100}, "t1")], 1500)
        kcache.put("k2", [({"body": "c" * 100}, {"body": "d" * 100}, "t2")], 1500)
        kcache.put("k3", [({"body": "e" * 100}, {"body": "f" * 100}, "t3")], 1500)
        self.assertIsNone(kcache.get("k1"))
        self.assertIsNotNone(kcache.get("k2"))
        self.assertIsNotNone(kcache.get("k3"))
        # Oversized entry (> max_bytes) is safely skipped without evicting live entries
        kcache.put("huge", [({"body": "z"}, {"body": "z"}, "tz")], 10000)
        self.assertIsNone(kcache.get("huge"))
        self.assertIsNotNone(kcache.get("k3"))

        epool = EntityIndexPool(maxsize=2)
        self.addCleanup(epool.close)
        i1 = epool.get("v1", "/tmp/a", [1, 1], 1, ["E"])
        i2 = epool.get("v2", "/tmp/b", [1, 2], 1, ["E"])
        i3 = epool.get("v3", "/tmp/c", [1, 3], 1, ["E"])
        self.assertEqual(len(epool.items), 2)
        self.assertIsNot(i1, i3)
        self.assertIsNot(i2, i3)

        with tempfile.TemporaryDirectory(prefix="vera-r4-harsh-", dir="/tmp") as td:
            root = Path(td).resolve()
            _, wb = self._make_app(root)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            svc = wb.obsidian
            vq = VaultQuery(svc)

            vroot = root / "harsh_vault"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            ents = vroot / "Notes"
            ents.mkdir()
            for i in range(15):
                (ents / f"H_{i:02d}.md").write_text(
                    f"---\naliases: [并发词_{i:02d}]\n---\nbody\n", encoding="utf-8"
                )
            # Hostile filesystem fixtures: truncated frontmatter, non-UTF-8, chmod 000, symlink
            (ents / "truncated.md").write_bytes(b"---\naliases: [NEVER]\n")
            (ents / "bad_utf8.md").write_bytes(b"---\naliases:\n  - \xff\xfe\n---\nbody\n")
            locked = ents / "locked.md"
            locked.write_text("---\naliases: [权限恢复词]\n---\n", encoding="utf-8")
            locked.chmod(0o000)
            self.addCleanup(lambda: locked.chmod(0o600) if locked.exists() else None)
            outside = root / "ext_secret"
            outside.mkdir()
            (outside / "leak.md").write_text("---\naliases: [外泄词]\n---\n", encoding="utf-8")
            (ents / "sym_leak.md").symlink_to(outside / "leak.md")

            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {
                    "expected_epoch": v["epoch"],
                    "enabled": True,
                    "outputs": ["minutes", "knowledge"],
                    "match_folders": ["Notes"],
                    "ack_local_visibility": True,
                },
            )
            vid = v["id"]

            # Harsh B: A platform without kqueue must support the stat path.
            with patch("live.obsidian_query.select", object()):
                r_emfile = vq.entities(owner, vid, "并发词_05")
            self.assertEqual(len(r_emfile["candidates"]), 1)
            self.assertEqual(vq.entities(owner, vid, "外泄词")["candidates"], [])
            self.assertEqual(vq.entities(owner, vid, "NEVER")["candidates"], [])
            self.assertEqual(vq.entities(owner, vid, "权限恢复词")["candidates"], [])

            # Restore permissions on locked.md -> recovered immediately!
            locked.chmod(0o600)
            self.assertEqual(len(vq.entities(owner, vid, "权限恢复词")["candidates"]), 1)

            # Harsh C: Concurrent readers + mid-flight file writes/creates/deletes + Knowledge reads
            _seed_knowledge_meetings(wb, owner, svc, vid, 12, segs_per_meeting=4)
            kn = Knowledge(svc)
            stop = threading.Event()
            errors = []

            def entity_reader():
                while not stop.is_set():
                    try:
                        res = vq.entities(owner, vid, "并发词_01")
                        if len(res["candidates"]) != 1:
                            errors.append(("entity_missing", res))
                            return
                    except Exception as exc:
                        errors.append(("entity_reader", repr(exc)))
                        return

            def knowledge_reader():
                while not stop.is_set():
                    try:
                        view = kn.list(owner, "m-r4-k-000", vid)
                        if len(view["groups"]) != 12:
                            errors.append(("know_count", len(view["groups"])))
                            return
                    except Exception as exc:
                        errors.append(("knowledge_reader", repr(exc)))
                        return

            def file_mutator():
                for step in range(40):
                    p = ents / f"churn_{step % 5}.md"
                    p.write_text(
                        f"---\naliases: [动态词_{step}]\n---\nbody {step}\n",
                        encoding="utf-8",
                    )
                    if step % 3 == 0 and p.exists():
                        p.unlink()

            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = [
                    pool.submit(entity_reader),
                    pool.submit(entity_reader),
                    pool.submit(knowledge_reader),
                    pool.submit(knowledge_reader),
                ]
                mut = pool.submit(file_mutator)
                mut.result(timeout=15)
                stop.set()
                for fut in futs:
                    fut.result(timeout=15)

            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
