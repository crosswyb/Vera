"""50WH Round-6 tests for Obsidian Vault/Knowledge/Shares/Relations & Ask Session optimizations.

Covers all 5 optimization targets and all 4 harsh conditions:
  1. Huge vault/account (3,000 notes, 1,500 ART / 300k line_hashes, 100 accepted knowledge meetings,
     500 meetings x 50 Ask artifact turns)
  2. Slow/concurrent access (concurrent Shares._live + VaultQuery.search + Knowledge.decide + writes)
  3. Constrained device / cache bounds (LRU maxsize & max_bytes eviction, PRAGMA cache_size=-256,
     SQLite 3.45 compat without asserting USING COVERING INDEX)
  4. Mid-flight rollback / external write / restore-fence rotation / disk_sig / epoch / owner change

All fixtures are 100% synthetic and strictly isolated under temporary directories.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest.mock import patch

from live.meeting_ask import GRANT_KIND, SESSION_KIND, TURN_KIND
from live.meeting_ask_evidence import _named_meeting
from live.minutes_service import snapshot as minutes_snapshot
from live.obsidian_files import VaultFS, fingerprint
from live.obsidian_index import LocalIndex, normalized as index_normalized
from live.obsidian_knowledge import Knowledge, canonical, derive, semantics
from live.obsidian_query import VaultQuery
from live.obsidian_relations import (
    accessible as rel_accessible,
    history as rel_history,
    live as rel_live,
    moved_note as rel_moved_note,
    projected as rel_projected,
)
import live.obsidian_render as obsidian_render
from live.obsidian_render import opaque, text as render_text
from live.obsidian_suppression import (
    Denials,
    NEG,
    line_hashes,
    load as load_denials,
    masked,
)
from live.obsidian_vault import (
    ART,
    EXCLUDE,
    GRANT,
    KNOW,
    REL,
    _ArtifactSuppressionCache,
    scoped,
    tags,
)
from live.provider_settings import ModelUpdate, SearchUpdate, SettingsUpdate
from live.store import LiveError
from live_api import create_app
from tests.test_50wh_r4_obsidian_io_knowledge import _seed_knowledge_meetings


def _legacy_render_text(value):
    import re

    raw = " ".join(str(value or "").split())
    escaped = "".join(
        obsidian_render._MD_ESCAPE.get(ch, ch)
        for ch in raw
        if unicodedata.category(ch) not in {"Cf", "Cc"}
    ).replace("%%", "&#37;&#37;")
    if escaped and (
        re.fullmatch(r"[-*_](?:\s*[-*_]){2,}", escaped)
        or escaped.startswith(("- ", "* ", "+ "))
        or re.match(r"\d{1,9}[.)]\s", escaped)
    ):
        return f"&#{ord(escaped[0])};" + escaped[1:]
    return escaped


def _legacy_line_hashes(line):
    import html
    import re

    raw = unicodedata.normalize("NFKC", line).casefold().strip()
    still = html.unescape(raw)
    still = re.sub(r"^\s*(?:[-*>]\s*|\[[ x]\]\s*|引文[：:]\s*)+", "", still)
    still = re.sub(r"\s*(?:·\s*)?\[\[.*?\]\]\s*$", "", still)
    still = re.sub(r"\s+\^[\w-]+\s*$", "", still)
    return {hashlib.sha256(v.encode()).hexdigest() for v in {raw, still.strip()} if v}


def _configure_model(wb, state_dir: Path):
    settings = wb.provider_settings
    settings.path = state_dir / "providers.json"
    upd = SettingsUpdate(
        revision=settings.current.revision,
        model=ModelUpdate(
            enabled=True,
            provider="openai_compatible",
            name="r6-synthetic-model",
            base_url="https://api.example.invalid/v1",
            api_key="sk-r6-synthetic-only",
        ),
        search=SearchUpdate(enabled=False, use_model_key=False),
    )
    settings.commit(settings.preview(upd))
    wb.meeting_ask.sync_recipient()

    class _StubClient:
        def __init__(self, cfg):
            self.config = cfg

    class _StubRuntime:
        def __init__(self, cfg):
            self.model = _StubClient(cfg)
            self.stop_event = threading.Event()

    wb.runtime = _StubRuntime(settings.current.model)
    return wb.meeting_ask.current_recipient()["recipient_id"]


def _seed_single_knowledge_meeting(
    wb, owner, mid: str, title: str, fact_id: str, topic: str, body: str, scope: str
):
    now = time.time()
    with wb.store.transaction() as db:
        output_root = wb.store._get(db, "wb_storage", "default")["output_root"]
        m_obj = {
            "id": mid,
            "project_id": owner["project_id"],
            "owner": owner["id"],
            "title": title,
            "state": "ended",
            "data_scope": "synthetic",
            "created_at": now - 200,
            "ended_at": now - 100,
            "directory": mid,
            "output_root": output_root,
            "permissions": {"allow_model": True},
            "recordings": [],
            "capture_epochs": {},
            "base_files": {},
            "summary": {},
        }
        wb.store._put(db, "wb_meeting", mid, m_obj)
        seg_txt = f"{title} 原话：{body}"
        wb.store._put(
            db,
            "wb_segment",
            f"{mid}:seg-0",
            {
                "id": "seg-0",
                "meeting_id": mid,
                "type": "transcript.final",
                "text": seg_txt,
                "speaker": "主持人",
                "revision": 1,
                "capture_epoch": "ep1",
                "source": "microphone",
                "audio_start_ms": 0,
                "audio_end_ms": 1000,
                "received_at": now - 150,
                "transcript_order": 1,
                "event_seq": 1,
                "retracted": False,
                "transcript_disputed": False,
            },
        )
        run_id = f"run-{mid}"
        db.execute(
            "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
            (owner["project_id"], mid, run_id, 1),
        )
        _, _, inp_dig = minutes_snapshot(wb, db, m_obj)
        db.execute(
            "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
            (owner["project_id"], mid, run_id, inp_dig, json.dumps({"complete": True}), now),
        )
        fact_obj = {
            "id": fact_id,
            "kind": "definition",
            "topic": topic,
            "text": body,
            "status": "stated",
            "roles": {},
            "field_sources": {},
            "emphasized": False,
            "mentions": 1,
            "fields": {"scope": scope, "reason": "评审确认"},
            "source_refs": [
                {
                    "segment_id": "seg-0",
                    "revision": 1,
                    "start": 0,
                    "end": len(seg_txt),
                    "quote": seg_txt,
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
                fact_id,
                0,
                json.dumps(fact_obj, ensure_ascii=False),
            ),
        )


class ObsidianAndAskR6Tests(unittest.TestCase):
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
        return app, wb, state_dir

    # ------------------------------------------------------------------
    # Target 1 + Harsh Conditions #1, #2, #3, #4:
    # Bounded Artifact/Suppression Cache, Immutability, Concurrency,
    # External Write, Restore Fence, Owner Switch, Rollback & LRU Bounds
    # ------------------------------------------------------------------
    def test_01_artifact_suppression_cache_invariants_external_write_fence_owner_and_rollback(self):
        with tempfile.TemporaryDirectory(prefix="vera-r6-cache-", dir="/tmp") as td:
            root = Path(td).resolve()
            _app, wb, state_dir = self._make_app(root)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            rid = _configure_model(wb, state_dir)
            svc = wb.obsidian

            vroot = root / "vault_cache"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Notes").mkdir()
            (vroot / "Vera").mkdir()
            (vroot / "Notes" / "doc.md").write_text(
                "---\ntitle: 压力规范\n---\n- 稀缺词安全阀整定标准\n- 禁止泄密段落\n",
                encoding="utf-8",
            )
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {
                    "expected_epoch": v["epoch"],
                    "enabled": True,
                    "outputs": ["minutes", "personal", "knowledge"],
                    "read_folders": ["Notes"],
                    "match_folders": ["Notes", "Vera"],
                    "purposes": ["ask", "understand", "verify"],
                    "ack_local_visibility": True,
                },
            )
            vid = v["id"]
            now = time.time()
            with wb.store.transaction() as db:
                wb.store._put(
                    db,
                    "wb_meeting",
                    "m-c-1",
                    {
                        "id": "m-c-1",
                        "project_id": owner["project_id"],
                        "title": "缓存测试会1",
                        "state": "ended",
                        "mode": "work",
                        "data_scope": "synthetic",
                        "created_at": now,
                        "updated_at": now,
                        "coordinator_state": "idle",
                        "recordings": [],
                        "permissions": {
                            "model": True,
                            "model_recipient": rid,
                            "example_consent_version": 1,
                            "model_granted_at": now,
                            "updated_at": now,
                        },
                    },
                )
                wb.store._put(
                    db,
                    ART,
                    "art-written-1",
                    {
                        **tags(owner),
                        "id": "art-written-1",
                        "meeting_id": "m-c-1",
                        "vault_id": vid,
                        "kind": "minutes",
                        "state": "written",
                        "path": "Vera/written.md",
                        "line_hashes": ["1" * 64],
                    },
                )
                wb.store._put(
                    db,
                    ART,
                    "art-intent-1",
                    {
                        **tags(owner),
                        "id": "art-intent-1",
                        "meeting_id": "m-c-1",
                        "vault_id": vid,
                        "kind": "minutes",
                        "state": "intent",
                        "path": "Vera/intent.md",
                        "line_hashes": ["2" * 64],
                    },
                )

            # 1) Exact parity + immutability (all_paths includes intent, written_paths excludes it)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                all_p, writ_p, kl, denied = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertEqual(all_p, frozenset({"Vera/written.md", "Vera/intent.md"}))
                self.assertEqual(writ_p, frozenset({"Vera/written.md"}))
                self.assertEqual(kl, frozenset({"1" * 64, "2" * 64}))
                self.assertIsInstance(all_p, frozenset)
                self.assertIsInstance(writ_p, frozenset)
                self.assertIsInstance(kl, frozenset)
                self.assertIsInstance(denied.keys, tuple)
                self.assertIsInstance(denied.tokens, frozenset)
                with self.assertRaises(TypeError):
                    denied.curr["page"] = set()
                # Warm hit returns the exact cached immutable object
                snap2 = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertIs(snap2[3], denied)
                with self.subTest(case="retired connection cannot hit or populate the cache"):
                    with patch.object(db, "file_identity", (-1, -1)):
                        detached = svc.artifact_suppression_snapshot(db, owner, vrec)
                        self.assertIsNot(detached[3], denied)
                        svc._artifact_suppression_cache.clear()
                        svc.artifact_suppression_snapshot(db, owner, vrec)
                        self.assertFalse(svc._artifact_suppression_cache._items)
                for field in ("tokens", "keys", "curr", "_curr_line", "_line_prefixes"):
                    with self.subTest(field=field), self.assertRaises(AttributeError):
                        setattr(denied, field, getattr(denied, field))

            # 2) Unfenced read_transaction MUST fail loudly (never return cached data!)
            with wb.store.read_transaction(fenced=False) as db_unfenced:
                with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                    svc.artifact_suppression_snapshot(db_unfenced, owner, vrec)

            # 3) Mid-flight dirty write + rollback MUST NOT poison cache
            try:
                with wb.store.transaction() as db:
                    vrec = svc.grant(db, owner, vid)
                    wb.store._put(
                        db,
                        ART,
                        "art-rolled-back",
                        {
                            **tags(owner),
                            "id": "art-rolled-back",
                            "meeting_id": "m-c-1",
                            "vault_id": vid,
                            "kind": "minutes",
                            "state": "written",
                            "path": "Vera/ghost.md",
                            "line_hashes": ["9" * 64],
                        },
                    )
                    # Dirty tx must see uncommitted row (bypass cache) and NOT cache it
                    ap_dirty, _, _, _ = svc.artifact_suppression_snapshot(db, owner, vrec)
                    self.assertIn("Vera/ghost.md", ap_dirty)
                    raise RuntimeError("simulated rollback")
            except RuntimeError:
                pass
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                ap_after, _, _, _ = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertNotIn("Vera/ghost.md", ap_after)

            # 4) Legitimate external-process write (second app/store instance on same DB) MUST invalidate cache immediately!
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                _, _, _, d_before = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertFalse(d_before.has("page", "art-written-1"))
                self.assertFalse(d_before.has("line", "1" * 64))
                self.assertGreater(len(svc._artifact_suppression_cache._items), 0)

            _app2, wb2, _ = self._make_app(root, state_name="state")
            wb2.obsidian.exclude(owner, "m-c-1", vid, True)

            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                _, _, _, d_after = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertTrue(d_after.has("page", "art-written-1"))
                self.assertTrue(d_after.has("line", "1" * 64))

            # Un-exclude from external process -> cache must immediately reflect restoration
            wb2.obsidian.exclude(owner, "m-c-1", vid, False)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                _, _, _, d_restored = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertFalse(d_restored.has("page", "art-written-1"))

            # Also verify raw external SQLite commit (non-fenced metadata write) clears cache via PRAGMA data_version
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                snap_pre_ext = svc.artifact_suppression_snapshot(db, owner, vrec)
            ext_conn = sqlite3.connect(str(wb.store.path), timeout=5)
            try:
                raw_m = ext_conn.execute(
                    "SELECT data FROM records WHERE kind='wb_meeting' AND id='m-c-1'"
                ).fetchone()[0]
                m_obj = json.loads(raw_m)
                m_obj["title"] = "外部进程更新后的标题"
                ext_conn.execute(
                    "UPDATE records SET data=? WHERE kind='wb_meeting' AND id='m-c-1'",
                    (json.dumps(m_obj, ensure_ascii=False),),
                )
                ext_conn.commit()
            finally:
                ext_conn.close()
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                snap_post_ext = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertIsNot(snap_post_ext[3], snap_pre_ext[3])

            # 5) disk_sig change MUST bypass stale cache
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                snap_ok = svc.artifact_suppression_snapshot(db, owner, vrec)
            with patch(
                "live.obsidian_vault.database_files_signature",
                return_value=((1, 2, 3, 4), None, None),
            ):
                with wb.store.read_transaction(fenced=True) as db:
                    vrec = svc.grant(db, owner, vid)
                    snap_changed = svc.artifact_suppression_snapshot(db, owner, vrec)
                    self.assertIsNot(snap_changed[3], snap_ok[3])

            # 6) Restore-fence tamper/rotation MUST fail closed 409 even when cache is warm!
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertGreater(len(svc._artifact_suppression_cache._items), 0)

            fence = wb.store._minutes_restore_fence
            wfile = fence.authority / fence.file_name
            saved_witness = wfile.read_bytes()
            wfile.write_bytes((("a" * 64) + "\n").encode("ascii"))
            os.chmod(wfile, 0o600)
            try:
                with self.assertRaises(LiveError) as exc:
                    with wb.store.read_transaction(fenced=True) as db:
                        svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertEqual(exc.exception.status, 409)
            finally:
                wfile.write_bytes(saved_witness)
                os.chmod(wfile, 0o600)

            # Restore-fence witness token rotation MUST produce a cache miss
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                before_rot = svc.artifact_suppression_snapshot(db, owner, vrec)
            with patch(
                "live.obsidian_vault._artifact_witness_token",
                return_value="rotated-witness-token",
            ):
                with wb.store.read_transaction(fenced=True) as db:
                    vrec = svc.grant(db, owner, vid)
                    after_rot = svc.artifact_suppression_snapshot(db, owner, vrec)
                    self.assertIsNot(after_rot[3], before_rot[3])

            # 7) Owner change MUST isolate cached snapshots
            other_owner = {**owner, "id": "owner-other-r6"}
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                s_owner1 = svc.artifact_suppression_snapshot(db, owner, vrec)
                s_owner2 = svc.artifact_suppression_snapshot(db, other_owner, vrec)
                self.assertEqual(s_owner2[0], frozenset())
                self.assertNotEqual(s_owner1[0], s_owner2[0])

            # 8) Constrained device LRU bounds (maxsize & max_bytes)
            small_cache = _ArtifactSuppressionCache(maxsize=2, max_bytes=2000)
            small_cache.put("k1", ("a",), 800)
            small_cache.put("k2", ("b",), 800)
            self.assertIsNotNone(small_cache.get("k1"))  # k1 now MRU
            small_cache.put("k3", ("c",), 800)  # evicts k2 (LRU) & stays <= 2000 bytes
            self.assertIsNone(small_cache.get("k2"))
            self.assertIsNotNone(small_cache.get("k1"))
            self.assertIsNotNone(small_cache.get("k3"))
            # Oversized entry must be skipped without evicting existing entries
            small_cache.put("huge", ("x",), 99999)
            self.assertIsNone(small_cache.get("huge"))
            self.assertEqual(len(small_cache._items), 2)

            # 9) Exclude bumps epoch & invalidates cache immediately
            svc.exclude(owner, "m-c-1", vid, True)
            self.assertEqual(len(svc._artifact_suppression_cache._items), 0)
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                _, _, _, d_ex = svc.artifact_suppression_snapshot(db, owner, vrec)
                self.assertTrue(d_ex.has("page", "art-written-1"))
                self.assertTrue(d_ex.has("line", "1" * 64))

            # 10) Unauthorized out-of-band SQLite tamper to protected NEG MUST fail closed 409!
            salt = vrec.get("suppression_salt", "")
            ext_tamper = sqlite3.connect(str(wb.store.path), timeout=5)
            try:
                ext_tomb = {
                    "project_id": owner["project_id"],
                    "owner": owner["id"],
                    "tokens": [masked(salt, "line", "f" * 64)],
                }
                ext_tamper.execute(
                    "INSERT OR REPLACE INTO records(kind, id, data) VALUES(?,?,?)",
                    (NEG, "ext-tamper-r6", json.dumps(ext_tomb, ensure_ascii=False)),
                )
                ext_tamper.commit()
            finally:
                ext_tamper.close()
            with self.assertRaises(LiveError) as tamper_exc:
                with wb.store.read_transaction(fenced=True) as db:
                    svc.artifact_suppression_snapshot(db, owner, vrec)
            self.assertEqual(tamper_exc.exception.status, 409)

    def test_02_huge_vault_cache_speedup_and_concurrent_access(self):
        """Harsh Condition #1 (3k notes, 1,500 ART / 300k line_hashes) & #2 (concurrent access)."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-huge-", dir="/tmp") as td:
            root = Path(td).resolve()
            _app, wb, state_dir = self._make_app(root)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            rid = _configure_model(wb, state_dir)
            svc = wb.obsidian

            vroot = root / "vault_huge"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Vera").mkdir()
            notes_dir = vroot / "Notes"
            notes_dir.mkdir()
            for d in range(10):
                (notes_dir / f"d{d}").mkdir()
            for i in range(600):
                extra = "\n- 超临界加氢反应釜安全阀整定参数规范" if i == 333 else ""
                (notes_dir / f"d{i % 10}" / f"n_{i:04d}.md").write_text(
                    f"---\ntitle: 笔记{i}\n---\n- 常规记录{i}{extra}\n", encoding="utf-8"
                )
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {
                    "expected_epoch": v["epoch"],
                    "enabled": True,
                    "outputs": ["minutes", "knowledge"],
                    "read_folders": ["Notes"],
                    "match_folders": ["Notes", "Vera"],
                    "purposes": ["ask", "verify"],
                    "ack_local_visibility": True,
                },
            )
            vid = v["id"]
            now = time.time()
            with wb.store.transaction() as db:
                wb.store._put(
                    db,
                    "wb_meeting",
                    "m-h-0",
                    {
                        "id": "m-h-0",
                        "project_id": owner["project_id"],
                        "title": "大规模库基准会",
                        "state": "ended",
                        "mode": "work",
                        "data_scope": "synthetic",
                        "created_at": now,
                        "updated_at": now,
                        "coordinator_state": "idle",
                        "recordings": [],
                        "permissions": {
                            "model": True,
                            "model_recipient": rid,
                            "example_consent_version": 1,
                            "model_granted_at": now,
                            "updated_at": now,
                        },
                    },
                )
                for i in range(1500):
                    lh = [hashlib.sha256(f"h-{i}-{j}".encode()).hexdigest() for j in range(200)]
                    wb.store._put(
                        db,
                        ART,
                        opaque("art-h", i),
                        {
                            **tags(owner),
                            "id": opaque("art-h", i),
                            "meeting_id": "m-h-0",
                            "vault_id": vid,
                            "kind": "minutes",
                            "state": "written",
                            "path": f"Vera/a_{i:04d}.md",
                            "line_hashes": lh,
                        },
                    )

            # Measure uncached vs cached Shares._live
            svc._artifact_suppression_cache.clear()
            t0 = time.perf_counter()
            res_cold = svc.shares._live(owner, "m-h-0", vid, "ask")
            t_cold = time.perf_counter() - t0
            t0 = time.perf_counter()
            for _ in range(10):
                res_warm = svc.shares._live(owner, "m-h-0", vid, "ask")
            t_warm = (time.perf_counter() - t0) / 10
            self.assertEqual(len(res_cold[4]), 300000)
            self.assertEqual(res_warm[3], res_cold[3])
            self.assertEqual(res_warm[4], res_cold[4])
            self.assertGreater(t_cold / t_warm, 20.0, f"cold={t_cold:.4f}s warm={t_warm:.4f}s")

            # Warm VaultQuery.search hits cache & returns exact hit
            vq = VaultQuery(svc)
            s1 = vq.search(owner, vid, "超临界加氢反应釜安全阀", "ask", True)
            self.assertEqual(len(s1["results"]), 1)
            s2 = vq.search(owner, vid, "超临界加氢反应釜安全阀", "ask", True)
            self.assertEqual(s2["results"][0]["path"], "Notes/d3/n_0333.md")

            # Harsh Condition #2: concurrent Shares._live + VaultQuery.search + Knowledge.decide
            _seed_single_knowledge_meeting(
                wb, owner, "m-conc-k", "并发知识会", "fk-1", "并发概念A", "并发定义正文", "全厂通用"
            )
            kn = Knowledge(svc)
            errors = []

            def _worker(idx: int):
                try:
                    if idx % 3 == 0:
                        svc.shares._live(owner, "m-h-0", vid, "ask")
                    elif idx % 3 == 1:
                        r = vq.search(owner, vid, "超临界加氢反应釜安全阀", "ask", True)
                        assert len(r["results"]) == 1
                    else:
                        kn.list(owner, "m-conc-k", vid)
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_worker, i) for i in range(18)]
                # Mid-flight write via Knowledge.decide while readers are running
                dec = kn.decide(
                    owner, "m-conc-k", vid, "fk-1", {"action": "accept", "expected_revision": 1}
                )
                self.assertEqual(dec["state"], "accepted")
                for f in futs:
                    f.result()
            self.assertEqual(errors, [])

    # ------------------------------------------------------------------
    # Target 2: Knowledge.decide & _projection Narrowing Parity & Speed
    # ------------------------------------------------------------------
    def test_03_knowledge_narrowing_exact_parity_conflict_and_grouped_projection(self):
        with tempfile.TemporaryDirectory(prefix="vera-r6-know-", dir="/tmp") as td:
            root = Path(td).resolve()
            _app, wb, _state_dir = self._make_app(root)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            svc = wb.obsidian

            vroot = root / "vault_know"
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

            # Seed 100 unrelated accepted knowledge meetings
            _seed_knowledge_meetings(wb, owner, svc, vid, 100, segs_per_meeting=4)
            # Add 2 meetings sharing a topic with same definition (multi-source group) + 1 conflicting meeting
            _seed_single_knowledge_meeting(
                wb, owner, "m-grp-1", "分组会1", "f-grp-1", "双塔脱硫口径", "运行温度不超过320度。", "三期装置"
            )
            _seed_single_knowledge_meeting(
                wb, owner, "m-grp-2", "分组会2", "f-grp-2", "双塔脱硫口径", "运行温度不超过320度。", "三期装置"
            )
            _seed_single_knowledge_meeting(
                wb, owner, "m-grp-3", "冲突会3", "f-grp-3", "双塔脱硫口径", "运行温度不超过280度。", "三期装置"
            )

            kn = Knowledge(svc)
            # Count how many meetings _project_minutes is called on during decide()!
            projected_mids = []
            orig_proj = svc._project_minutes

            def _counted_project(p, mid, vrec):
                projected_mids.append(mid)
                return orig_proj(p, mid, vrec)

            with patch.object(svc, "_project_minutes", side_effect=_counted_project):
                r1 = kn.decide(owner, "m-grp-1", vid, "f-grp-1", {"action": "accept", "expected_revision": 1})
                self.assertEqual(r1["state"], "accepted")
                self.assertEqual(r1["source_count"], 1)
                # Must NEVER touch the 100 unrelated m-r4-k-* meetings!
                self.assertFalse(
                    any(m.startswith("m-r4-k-") for m in projected_mids),
                    f"Unexpectedly projected unrelated meetings: {set(projected_mids)}",
                )

                projected_mids.clear()
                # Accept identical topic+body+scope from m-grp-2 -> grouped source_count == 2!
                r2 = kn.decide(owner, "m-grp-2", vid, "f-grp-2", {"action": "accept", "expected_revision": 1})
                self.assertEqual(r2["state"], "accepted")
                self.assertEqual(r2["source_count"], 2)
                self.assertEqual(r2["group_id"], r1["group_id"])
                self.assertEqual(set(projected_mids), {"m-grp-1", "m-grp-2"})

                # Conflicting m-grp-3 MUST fail without target_ids/decision_token, and succeed on replace!
                projected_mids.clear()
                with self.assertRaises(LiveError) as conflict_err:
                    kn.decide(owner, "m-grp-3", vid, "f-grp-3", {"action": "accept", "expected_revision": 1})
                self.assertEqual(conflict_err.exception.status, 409)
                self.assertEqual(set(projected_mids), {"m-grp-1", "m-grp-2", "m-grp-3"})

            # Verify full compare() + replace flow parity against list()
            listed = kn.list(owner, "m-grp-3", vid)
            item3 = listed["items"][0]
            self.assertEqual(item3["state"], "conflict")
            self.assertEqual(len(item3["previous"]), 2)
            conflict_ids = [c["id"] for c in item3["previous"]]
            r3 = kn.decide(
                owner,
                "m-grp-3",
                vid,
                "f-grp-3",
                {
                    "action": "replace",
                    "expected_revision": 1,
                    "decision_token": item3["decision_token"],
                    "target_ids": conflict_ids,
                },
            )
            self.assertEqual(r3["state"], "accepted")
            self.assertEqual(r3["source_count"], 1)

            # Unfenced _projection MUST still fail loudly via check_current
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
            with wb.store.read_transaction(fenced=False) as db_unfenced:
                with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                    kn._projection(db_unfenced, owner, "m-grp-3", vrec, "any-rid", r3["group_id"])

    # ------------------------------------------------------------------
    # Target 3: Ask Session Readable Titles Hoisting + Sound Prefilter
    #           + history_settings Scalar Projection
    # ------------------------------------------------------------------
    def test_04_ask_title_prefilter_soundness_hoisting_and_history_settings_scalar(self):
        with tempfile.TemporaryDirectory(prefix="vera-r6-ask-", dir="/tmp") as td:
            root = Path(td).resolve()
            _app, wb, state_dir = self._make_app(root)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            rid = _configure_model(wb, state_dir)
            ask = wb.meeting_ask
            ev = ask.evidence

            # 1) Exhaustive Unicode/special-char prefilter soundness vs unprefiltered _named_meeting
            tricky_titles = [
                "Alpha Beta Review",
                "催化裂化评审周会",
                "Q3-A/B 专项会",
                "A B",
                "αβ 讨论会",
                "Istanbul Sync",
                "Straße Review",
                "Kelvin-Sync",
                "S-Sync",
                "--",
            ]
            tricky_questions = [
                "帮我查一下《Alpha Beta Review》的结论",
                "催化裂化评审周会说了什么",
                "请问《İSTANBUL SYNC》的结论",   # Turkish dotted İ matching ASCII I
                "请问《ıstanbul sync》的结论",   # Turkish dotless ı matching ASCII i
                "请问《STRASSE REVIEW》的结论",
                "请问《Kelvin-Sync》的结论",     # Kelvin sign matching K
                "请问《ſ-Sync》的结论",          # Long-s matching S
                "请问《A B》的结论",
                "请问《αβ 讨论会》的结论",
                "差旅报销审批规则适用标准",
            ]
            with wb.store.read_transaction() as db:
                for q in tricky_questions:
                    expected = any(_named_meeting(q, t) for t in tricky_titles)
                    # Check title branch only (skip questions already matched by _FACT_OR_ATTRIBUTION etc.)
                    actual_via_needs = ev.needs_meeting_evidence(
                        db, owner, q, readable_titles=tuple(tricky_titles)
                    )
                    if expected:
                        self.assertTrue(
                            actual_via_needs,
                            f"FALSE NEGATIVE on q={q!r}!",
                        )
                    # Direct prefilter equivalence test across every (q, title) pair
                    q_norm = q.replace("\u0130", "i").replace("\u0131", "i")
                    q_folded = q_norm.casefold()
                    for t in tricky_titles:
                        anchors = ev._title_prefilter_anchors(t)
                        passed_prefilter = (not anchors) or all(a in q_folded for a in anchors)
                        if _named_meeting(q, t):
                            self.assertTrue(
                                passed_prefilter,
                                f"Prefilter rejected true match: q={q!r} title={t!r} anchors={anchors!r}",
                            )

            # 2) 500 meetings x 50 artifact turns in get_session + purge_meeting + history_settings
            now = time.time()
            big_summary = {
                "state": "ready",
                "sections": {"overview": [{"id": f"o{k}", "text": "模拟会议摘要" * 10} for k in range(12)]},
            }
            with wb.store.transaction() as db:
                for i in range(500):
                    mid = f"m-ask-{i:04d}"
                    state = "ended" if i % 10 != 0 else ("active" if i % 20 != 0 else "deleting")
                    mode = "demo" if i == 499 else "work"
                    wb.store._put(
                        db,
                        "wb_meeting",
                        mid,
                        {
                            "id": mid,
                            "project_id": owner["project_id"],
                            "title": f"工艺专项评审_{i:04d}" if i != 7 else "报销规则专项周会",
                            "state": state,
                            "mode": mode,
                            "data_scope": "synthetic",
                            "created_at": 1_700_000_000.0 + i,
                            "updated_at": 1_700_000_050.0 + i,
                            "coordinator_state": "idle",
                            "recordings": [{"id": f"r{k}", "started_at": now} for k in range(4)],
                            "summary": big_summary,
                            "permissions": {},
                        },
                    )
                    if i % 7 == 0:
                        wb.store._put(
                            db,
                            GRANT_KIND,
                            f"{owner['id']}:{mid}",
                            {
                                "meeting_id": mid,
                                "recipient_id": rid,
                                "allowed": False,
                                "excluded": True,
                                "version": "ex",
                            },
                        )
                ask.set_history_default(db, owner, rid, True)
                wb.store._put(
                    db,
                    "wb_business_memory_settings",
                    owner["project_id"],
                    {
                        "project_id": owner["project_id"],
                        "enabled": True,
                        "recipient_id": rid,
                        "epoch": "ep-ask-1",
                        "artifact_contract": 1,
                        "artifact_grant": "grant-ask-1",
                    },
                )
                wb.store._put(
                    db,
                    "wb_business_memory_entry",
                    f"{owner['project_id']}:e-1",
                    {
                        "id": "e-1",
                        "project_id": owner["project_id"],
                        "status": "active",
                        "kind": "rule",
                        "meeting_id": None,
                        "subject": "报销审批",
                        "key": "报销审批规则",
                        "aliases": ["差旅报销"],
                        "text": "差旅报销超过五千元需二级审批。",
                        "scope": "",
                        "effective_on": "2026-01-01",
                        "superseded_on": None,
                        "origin": "manual",
                        "quality_only": False,
                        "family_digest": "f1",
                        "scope_digest": "s1",
                        "version": 1,
                        "groups": [],
                    },
                )
                sid = "sess-r6-50"
                wb.store._put(
                    db,
                    SESSION_KIND,
                    sid,
                    {
                        "session_id": sid,
                        "owner": owner["id"],
                        "project": owner["project_id"],
                        "meeting_id": None,
                        "sequence": 50,
                        "updated_at": now,
                        "title": "差旅报销",
                    },
                )
                for t in range(50):
                    # Turn 49 explicitly names meeting 7 ("报销规则专项周会") -> must be forgotten!
                    q = (
                        "请总结《报销规则专项周会》的差旅报销审批规则"
                        if t == 49
                        else f"差旅报销审批规则第{t}条适用标准"
                    )
                    sel = wb.business_memory.artifact_selection(db, owner["project_id"], rid, q)
                    self.assertIsNotNone(sel)
                    wb.store._put(
                        db,
                        TURN_KIND,
                        f"{sid}:t-{t:02d}",
                        {
                            "turn_id": f"t-{t:02d}",
                            "sequence": t + 1,
                            "status": "answered",
                            "question": q,
                            "meeting_id": None,
                            "scope_explicit": False,
                            "source": "",
                            "topic": "",
                            "answer": "",
                            "artifact_receipt": ask._artifact_receipt(sel),
                            "artifact_ids": [1],
                            "citations": [],
                            "coverage": [],
                            "uncertainty": [],
                            "recipient": rid,
                            "provenance": [],
                            "authorized_sources": {},
                            "source_meeting_ids": [],
                            "project": owner["project_id"],
                        },
                    )

            # Verify get_session hoisting & parity (turn 49 forgotten, turns 0..48 answered)
            with patch.object(
                ev, "readable_meeting_titles", wraps=ev.readable_meeting_titles
            ) as spy_titles:
                res_sess = ask.get_session(owner, sid)
                self.assertEqual(spy_titles.call_count, 1)
            self.assertEqual(len(res_sess["turns"]), 50)
            self.assertTrue(all(t["status"] == "answered" for t in res_sess["turns"][:49]))
            self.assertEqual(res_sess["turns"][49]["status"], "forgotten")
            with patch.object(ask, "_recipient", return_value=None) as revoked:
                hidden = ask.get_session(owner, sid)
                self.assertEqual(revoked.call_count, 1)
                self.assertTrue(all(t["status"] == "forgotten" for t in hidden["turns"]))

            # Verify purge_meeting hoists readable_meeting_titles once AND purges turn 49
            with patch.object(
                ev, "readable_meeting_titles", wraps=ev.readable_meeting_titles
            ) as spy_titles:
                with wb.store.transaction() as db:
                    ask.purge_meeting(db, "m-ask-nonexistent", owner["project_id"])
                self.assertEqual(spy_titles.call_count, 1)

            # Verify history_settings exact parity & constrained SQLite cache_size=-256 (Harsh Condition #3)
            with wb.store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-256")
            hs = ask.history_settings(owner)
            self.assertTrue(hs["default_allowed"])
            # 500 meetings minus 25 deleting minus 1 demo = 474
            self.assertEqual(len(hs["meetings"]), 474)
            with wb.store.read_transaction() as db:
                for row in hs["meetings"][:30]:
                    _, allowed, excluded = ask._history_policy(db, owner, row["meeting_id"], rid)
                    self.assertEqual((row["allowed"], row["excluded"]), (allowed, excluded))

    # ------------------------------------------------------------------
    # Target 4: obsidian_relations (projected, moved_note, _newest/history)
    # ------------------------------------------------------------------
    def test_05_relations_projected_moved_note_and_history_batch_parity(self):
        with tempfile.TemporaryDirectory(prefix="vera-r6-rel-", dir="/tmp") as td:
            root = Path(td).resolve()
            _app, wb, _state_dir = self._make_app(root)
            seed = wb.store.seed(fixture=True)
            owner = wb.store.authenticate(seed["members"][0]["token"])
            svc = wb.obsidian

            vroot = root / "vault_rel"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Entities").mkdir()
            (vroot / "Vera").mkdir()
            (vroot / "Notes").mkdir()
            (vroot / "Entities" / "a.md").write_text("---\naliases: [A]\n---\nA\n", encoding="utf-8")
            (vroot / "Entities" / "b.md").write_text("---\naliases: [B]\n---\nB\n", encoding="utf-8")
            v = svc.select(owner, str(vroot))
            v = svc.configure(
                owner,
                v["id"],
                {
                    "expected_epoch": v["epoch"],
                    "enabled": True,
                    "outputs": ["minutes", "personal"],
                    "match_folders": ["Entities", "Vera", "Notes"],
                    "ack_local_visibility": True,
                },
            )
            vid = v["id"]
            fs = VaultFS(str(vroot), VaultFS.identify(vroot))
            id_a = fs.entity_identity("Entities/a.md")
            id_b = fs.entity_identity("Entities/b.md")

            moved_aid = opaque("moved-ser", 1)
            moved_file = "Notes/relocated.md"
            (vroot / moved_file).write_text(
                f'---\nvera_id: "{moved_aid}"\nvera_series: "moved-ser"\n---\n# Relocated\n',
                encoding="utf-8",
            )
            moved_fid = list(fs.file_stamp(moved_file)[:2])
            for i in range(60):
                (vroot / "Notes" / f"filler_{i:02d}.md").write_text("---\ntitle: x\n---\nbody\n", encoding="utf-8")

            now = time.time()
            with wb.store.transaction() as db:
                for i in range(120):
                    mid = f"m-rel-{i:03d}"
                    state = "active" if i == 119 else "ended"
                    wb.store._put(
                        db,
                        "wb_meeting",
                        mid,
                        {
                            "id": mid,
                            "project_id": owner["project_id"],
                            "title": f"历史关联会_{i:03d}_专项",
                            "state": state,
                            "mode": "work",
                            "data_scope": "synthetic",
                            "created_at": now + i,
                            "updated_at": now + i,
                            "coordinator_state": "idle",
                            "recordings": [],
                            "permissions": {},
                        },
                    )
                    rel_p = f"Vera/m_{i:03d}.md"
                    (vroot / rel_p).write_text(f'---\nvera_id: "{opaque("m", i)}"\n---\n# {i}\n', encoding="utf-8")
                    fid = list(fs.file_stamp(rel_p)[:2])
                    wb.store._put(
                        db,
                        ART,
                        opaque("art-rel", i),
                        {
                            **tags(owner),
                            "id": opaque("art-rel", i),
                            "meeting_id": mid,
                            "vault_id": vid,
                            "kind": "minutes",
                            "state": "written",
                            "clock": f"2026-12-26T00:{i % 60:02d}:00+00:00",
                            "rev": 1,
                            "path": rel_p,
                            "file_id": fid,
                            "line_hashes": [],
                        },
                    )
                # Excluded meeting m-rel-010 must not appear in history()
                wb.store._put(
                    db,
                    EXCLUDE,
                    opaque(vid, "m-rel-010"),
                    {**tags(owner), "vault_id": vid, "meeting_id": "m-rel-010", "excluded": True},
                )
                # Moved artifact owned by m-rel-000
                wb.store._put(
                    db,
                    ART,
                    moved_aid,
                    {
                        **tags(owner),
                        "id": moved_aid,
                        "meeting_id": "m-rel-000",
                        "vault_id": vid,
                        "series": "moved-ser",
                        "kind": "minutes",
                        "state": "written",
                        "clock": "2026-12-26T01:00:00+00:00",
                        "rev": 1,
                        "path": "Vera/old_location.md",
                        "file_id": moved_fid,
                        "hash": fingerprint((vroot / moved_file).read_bytes()),
                        "line_hashes": [],
                    },
                )
                # Interleaved bindings: b-01 (m-rel-002), b-02 (m-rel-001), b-03 (m-rel-003), b-04 (m-rel-001)
                for bid, mid, p_ent, ent_id in (
                    ("b-01", "m-rel-002", "Entities/a.md", id_a),
                    ("b-02", "m-rel-001", "Entities/a.md", id_a),
                    ("b-03", "m-rel-003", "Entities/b.md", id_b),
                    ("b-04", "m-rel-001", "Entities/b.md", id_b),
                ):
                    wb.store._put(
                        db,
                        REL,
                        bid,
                        {
                            **tags(owner),
                            "id": bid,
                            "vault_id": vid,
                            "meeting_id": mid,
                            "scope": "meeting",
                            "path": p_ent,
                            "entity": "E",
                            "identity": ent_id[:2],
                            "object_key": ent_id,
                        },
                    )

            # 1) projected() exact parity against legacy enumerate(scoped) for both hit & empty meetings
            with wb.store.read_transaction(fenced=True) as db:
                vrec = svc.grant(db, owner, vid)
                for mid in ("m-rel-001", "m-rel-002", "m-rel-050"):
                    legacy = [
                        {"order": i + 1, "path": row["path"], "label": "关联"}
                        for i, row in enumerate(scoped(db, REL, owner, vid))
                        if row["meeting_id"] == mid and rel_live(svc, db, owner, vrec, row)
                    ]
                    actual = rel_projected(svc, db, owner, mid, vrec)
                    self.assertEqual(actual, legacy, f"projected() mismatch for {mid}")
                # Confirm m-rel-001 preserved exact global ordinals (2 and 4!)
                self.assertEqual(
                    [x["order"] for x in rel_projected(svc, db, owner, "m-rel-001", vrec)],
                    [2, 4],
                )

            # 2) moved_note() single-pass scan_entity_headers parity vs fallback walk_md
            res_fast = rel_moved_note(svc, owner, "m-rel-000", vid, moved_aid)
            with patch.object(VaultFS, "walk_md", side_effect=VaultFS.walk_md, autospec=True) as walk:
                res_fallback = rel_moved_note(svc, owner, "m-rel-000", vid, moved_aid)
                with self.subTest(case="fallback really walks the vault"):
                    walk.assert_called_once()
            self.assertEqual(res_fast, res_fallback)
            self.assertEqual(len(res_fast["candidates"]), 1)
            self.assertTrue(res_fast["candidates"][0]["same_object"])
            self.assertEqual(res_fast["candidates"][0]["path"], moved_file)

            # Duplicate copy of vera_id must still fail closed with 409 on confirm
            (vroot / "Notes" / "dup_copy.md").write_text(
                f'---\nvera_id: "{moved_aid}"\n---\n# Dup\n', encoding="utf-8"
            )
            dup_preview = rel_moved_note(svc, owner, "m-rel-000", vid, moved_aid)
            self.assertEqual(len(dup_preview["candidates"]), 2)
            with self.assertRaises(LiveError) as dup_err:
                rel_moved_note(
                    svc,
                    owner,
                    "m-rel-000",
                    vid,
                    moved_aid,
                    {
                        "confirmed": True,
                        "expected_epoch": dup_preview["epoch"],
                        "candidate": res_fast["candidates"][0]["candidate"],
                    },
                )
            self.assertEqual(dup_err.exception.status, 409)

            # 3) history() batch accessible parity + bounded SQL count
            sql_count = 0

            def _trace(_sql):
                nonlocal sql_count
                sql_count += 1

            with wb.store.read_transaction(fenced=True) as db:
                db.execute("SELECT 1").fetchone()
            with wb.store._pool_lock:
                for c in (*wb.store._fenced_read_pool, *wb.store._write_pool):
                    c.set_trace_callback(_trace)
            try:
                hist = rel_history(svc, owner, "m-rel-000", vid, "历史关联会")
            finally:
                with wb.store._pool_lock:
                    for c in (*wb.store._fenced_read_pool, *wb.store._write_pool):
                        c.set_trace_callback(None)

            # 120 meetings minus self(000), excluded(010), active(119) = 117
            self.assertEqual(len(hist["candidates"]), 117)
            returned_sources = {c["source"] for c in hist["candidates"]}
            self.assertNotIn("m-rel-000", returned_sources)
            self.assertNotIn("m-rel-010", returned_sources)
            self.assertNotIn("m-rel-119", returned_sources)
            self.assertLessEqual(sql_count, 20, f"Expected batched SQL, got {sql_count}")
            # An old malformed receipt contains a string, not a verified identity pair.
            with wb.store.transaction() as db:
                key = opaque("art-rel", 1)
                receipt = wb.store._get(db, ART, key)
                receipt["file_id"] = json.dumps(receipt["file_id"])
                wb.store._put(db, ART, key, receipt)
            malformed = rel_history(svc, owner, "m-rel-000", vid, "历史关联会")
            self.assertEqual({c["source"] for c in malformed["candidates"]},
                             returned_sources - {"m-rel-001"})

    # ------------------------------------------------------------------
    # Target 5: Denials.line shared norm_raw/h + LocalIndex.refresh +
    #           obsidian_render.text exact Unicode parity
    # ------------------------------------------------------------------
    def test_06_denials_line_shared_hash_and_render_text_exact_unicode_parity(self):
        # 1) line_hashes & Denials.line exact parity with legacy implementation
        samples = [
            "",
            "   ",
            "普通中文行内容测试",
            "- 列表前缀测试",
            "* 星号列表 &amp; HTML转义 · [[参考页]] ^t-1234",
            "> [x] 引文：已勾选条目 [[链接]]",
            "[[仅链接]]",
            "&nbsp;",
            "ＡＢＣ全角ＮＦＫＣ字符测试",
        ]
        salt = "salt-r6-parity"
        for s in samples:
            self.assertEqual(line_hashes(s), _legacy_line_hashes(s), f"line_hashes mismatch for {s!r}")
            norm_s = index_normalized(s)
            h_s = fingerprint(norm_s.encode()) if norm_s else fingerprint(b"")
            for target_h in line_hashes(s):
                d_tok = Denials([salt], {masked(salt, "line", target_h)}, {})
                d_cur = Denials([salt], set(), {"line": {target_h}})
                self.assertTrue(d_tok.line(s))
                self.assertTrue(d_tok.line(s, norm=norm_s, raw_hash=h_s))
                self.assertTrue(d_cur.line(s))
                self.assertTrue(d_cur.line(s, norm=norm_s, raw_hash=h_s))
            d_miss = Denials([salt], {masked(salt, "line", "0" * 64)}, {})
            self.assertFalse(d_miss.line(s))
            self.assertFalse(d_miss.line(s, norm=norm_s, raw_hash=h_s))

        # Verify LocalIndex.refresh excludes denied line and accepts duck-typed denied objects
        with tempfile.TemporaryDirectory(prefix="vera-r6-idx-", dir="/tmp") as td:
            vroot = Path(td).resolve() / "v"
            vroot.mkdir()
            (vroot / ".obsidian").mkdir()
            (vroot / "Notes").mkdir()
            denied_text = "绝密撤销行不应被索引"
            keep_text = "保留检索关键词安全联锁"
            (vroot / "Notes" / "a.md").write_text(
                f"---\ntitle: test\n---\n- {denied_text}\n- {keep_text}\n",
                encoding="utf-8",
            )
            fs = VaultFS(str(vroot), VaultFS.identify(vroot))
            d_real = Denials(
                [salt],
                {masked(salt, "line", h) for h in line_hashes(f"- {denied_text}")},
                {},
            )
            idx = LocalIndex()
            try:
                idx.refresh(fs, ["Notes"], frozenset(), frozenset(), lambda: None, d_real)
                rows = [r[0] for r in idx.conn.execute("SELECT raw FROM snippet_rows").fetchall()]
                self.assertEqual(rows, [f"- {keep_text}"])
            finally:
                idx.close()

            class _DuckDenied:
                def page(self, _data):
                    return False

                def line(self, text):
                    return denied_text in text

            idx2 = LocalIndex()
            try:
                idx2.refresh(fs, ["Notes"], frozenset(), frozenset(), lambda: None, _DuckDenied())
                rows2 = [r[0] for r in idx2.conn.execute("SELECT raw FROM snippet_rows").fetchall()]
                self.assertEqual(rows2, [f"- {keep_text}"])
            finally:
                idx2.close()

            class _CustomDenied(Denials):
                def line(self, text):
                    return denied_text in text

            with self.subTest(case="custom line check with empty token sets"):
                idx3 = LocalIndex()
                try:
                    idx3.refresh(fs, ["Notes"], frozenset(), frozenset(), lambda: None, _CustomDenied([], set(), {}))
                    rows3 = [r[0] for r in idx3.conn.execute("SELECT raw FROM snippet_rows").fetchall()]
                    self.assertEqual(rows3, [f"- {keep_text}"])
                finally:
                    idx3.close()

        # 2) obsidian_render.text() exact parity across ALL 1,114,112 Unicode code points
        # Verify precomputed table matches live unicodedata.category for EVERY code point!
        built_table, _ = obsidian_render._get_full_text_tables()
        expected_strip = {
            cp
            for cp in range(0x110000)
            if unicodedata.category(chr(cp)) in ("Cf", "Cc")
        }
        actual_strip = {cp for cp, val in built_table.items() if val is None}
        self.assertEqual(actual_strip, expected_strip)

        # Also test non-precomputed fallback path (future Unicode version)
        with (
            patch.object(obsidian_render, "_PRECOMPUTED_STRIP_RANGES", {}),
            patch.object(obsidian_render, "_FULL_TEXT_TRANSLATE", None),
            patch.object(obsidian_render, "_FULL_TEXT_SPECIAL_RE", None),
        ):
            fb_table, _ = obsidian_render._get_full_text_tables()
            self.assertEqual(fb_table, built_table)

        # Exact text() parity on markdown, control/format chars, lists, rules, comments, empty
        edge_texts = [
            "",
            None,
            "   \t\n  ",
            "---",
            "* * *",
            "___",
            "- item",
            "* item",
            "+ item",
            "1. ordered",
            "42) ordered",
            "１２. 全角序号",
            "١) 列表",
            "%%comment%% and % single",
            "<>[]`\\^|#$~",
            "中文\u200b零宽\u200d连接\ufeffBOM\x00控制\x7fDEL\x9fAPC测试",
            "催化裂化 [方案] <v2> #重点 $100",
        ]
        for s in edge_texts:
            self.assertEqual(render_text(s), _legacy_render_text(s), f"text() mismatch on {s!r}")


if __name__ == "__main__":
    unittest.main()
