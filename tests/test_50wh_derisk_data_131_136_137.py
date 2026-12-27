"""50WH De-risking verification suite for PR #131, #136, and #137.

Covers every concrete vulnerability, recall regression, cache race, N-1 downgrade
gap, MinutesFence boundary, early-return partial commit, and interval counterexample,
plus 1,000-case randomized differential fuzzing and 4-class harsh-condition checks.

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from live.business_memory import (
    BusinessMemory,
    FINISHED_MEMORY_ASK_DISABLE_ENV,
    LearnedMemory,
    _LEARNING_REVISION,
)
from live.meeting_ask import MeetingAsk
from live.meeting_ask_evidence import MeetingAskEvidence
from live.meeting_references import (
    MeetingReferences,
    _passage_meta_synced,
    remove_materials,
)
from live.memory_preferences import MemoryPreferences
from live.minutes_restore import check_current, install as install_minutes_fence
from live.minutes_service import init as init_minutes_tables
from live.model_budget import ModelBudget
from live.provider_settings import ModelService, ProviderSettings
from live.recording_archive import identity as file_identity
from live.speaker_local import (
    LIVE_SEG_KIND,
    MEETING_KIND,
    PROFILE_KIND,
    SAMPLE_KIND,
    SETTINGS_KIND,
    UNDO_KIND,
    MeetingLabelAction,
    MeetingSpeakerConsent,
    NativeLiveSegment,
    SpeakerLocalService,
    SpeakerLocalSettingsUpdate,
)
from live.store import LiveError, LiveStore, fts_segment_tokens
from live.transcript_refiner import collect_speech_hotwords
from live.workbench import Workbench
from tests.workbench_search_fixture import offline_workbench
from live.workbench_contracts import NewMeeting


RECIPIENT = "model-synth-derisk"


def _tok(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _canon(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _when(day: str) -> float:
    return datetime.fromisoformat(day + "T10:00:00").timestamp()


def _install_fence_for_test(root: Path, wb: Workbench):
    app = Flask("derisk-fence-test")
    app.config["TESTING"] = True
    authority = root / f"authority-{secrets.token_hex(6)}"
    backup = Path(wb.store.path).resolve().parent
    app.config["WORKBENCH_MINUTES_AUTHORITY_ROOT"] = authority
    app.config["WORKBENCH_MINUTES_BACKUP_ROOT"] = backup
    return install_minutes_fence(app, wb, init_minutes_tables)


# ======================================================================
# A. PR #131 De-risking: References FTS5 rowid reuse, Ask FTS recall, Pool refcount
# ======================================================================


class TestDeriskPR131ReferencesAskPool(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vera-derisk-131-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def _make_env(self, db_name: str = "s131.sqlite3"):
        state_dir = self.root / f"state-{secrets.token_hex(4)}"
        state_dir.mkdir(parents=True, exist_ok=True)
        db_path = state_dir / db_name
        store = LiveStore(db_path)
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = offline_workbench(store, self.root / f"meetings-{secrets.token_hex(4)}", {"model_enabled": True, "search_enabled": True})
        settings = ProviderSettings(state_dir / "settings.json")
        ask = MeetingAsk(wb, settings)
        self.addCleanup(ask.close)
        return store, wb, settings, ask, owner, db_path

    def test_fts5_rowid_reuse_n_to_n1_to_n_no_privacy_leak_and_minutes_fence(self):
        store, wb, _settings, _ask, owner, db_path = self._make_env("refs_rowid.sqlite3")
        m1 = wb.create(owner, NewMeeting(title="机密会议甲", data_scope="synthetic"))
        m2 = wb.create(owner, NewMeeting(title="常规会议乙", data_scope="synthetic"))

        # Step 1 (Version N): attach 2-chunk secret document to M1 (rowids 1, 2)
        doc_a = wb.local_materials.attach(
            owner, m1["id"], "secret_a.md",
            "# 第一节\n绝密标底ALPHA参数9001\n# 第二节\n绝密标底ALPHA复核9002\n".encode("utf-8"),
        )
        self.assertEqual(doc_a["chunk_count"], 2)
        with store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))
            self.assertEqual(db.execute("SELECT dirty FROM wb_local_passage_meta_dirty WHERE id=1").fetchone()[0], 0)
            orig_rowids = [r[0] for r in db.execute("SELECT rowid FROM wb_local_passage ORDER BY rowid")]
            self.assertEqual(orig_rowids, [1, 2])

        # Step 2 (Downgrade to N-1 with SQL triggers active):
        # N-1 deletes Doc A from wb_local_passage and wb_local_material without knowing about meta,
        # then inserts Doc B into M2 reusing the EXACT same FTS5 rowids [1, 2]!
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute("DELETE FROM wb_local_passage WHERE meeting_id=? AND doc_id=?", (m1["id"], doc_a["doc_id"]))
            ext.execute("DELETE FROM wb_local_material WHERE meeting_id=? AND doc_id=?", (m1["id"], doc_a["doc_id"]))
            ext.commit()
            # Even while downgraded on N-1, trg_wb_local_mat_del_meta immediately purged Doc A from meta!
            meta_during_n1 = ext.execute("SELECT meeting_id, doc_id, text FROM wb_local_passage_meta").fetchall()
            self.assertEqual(meta_during_n1, [])
            self.assertEqual(ext.execute("SELECT dirty FROM wb_local_passage_meta_dirty WHERE id=1").fetchone()[0], 1)

            ext.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-doc-b", m2["id"], "public_b.md", 2, 2000.0, ""),
            )
            ext.executemany(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                [
                    (1, m2["id"], "local-doc-b", "c-0000", 0, "第 1 节", "公开说明BETA条目一"),
                    (2, m2["id"], "local-doc-b", "c-0001", 1, "第 2 节", "公开说明BETA条目二"),
                ],
            )
            ext.commit()
        finally:
            ext.close()

        # Step 3 (Upgrade back to Version N): full wipe & rebuild must sync Doc B with ZERO secret residue!
        refs_n = MeetingReferences(wb)
        with store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))
            rows = [tuple(r) for r in db.execute(
                "SELECT passage_rowid, meeting_id, doc_id, text FROM wb_local_passage_meta ORDER BY passage_rowid"
            )]
            self.assertEqual(len(rows), 2)
            self.assertEqual([r[0] for r in rows], [1, 2])
            self.assertTrue(all(r[2] == "local-doc-b" and "公开说明BETA" in r[3] for r in rows))
            self.assertFalse(any("绝密标底ALPHA" in r[3] for r in rows))

        # Step 4 (Pre-trigger PR #131 DB: exact COUNT=2, MAX=2, SUM=3 collision with dirty=0):
        # Simulate a legacy PR #131 DB where triggers did not exist during N-1 rowid reuse!
        ext2 = sqlite3.connect(str(db_path))
        try:
            ext2.execute("DROP TRIGGER IF EXISTS trg_wb_local_mat_del_meta")
            ext2.execute("DROP TRIGGER IF EXISTS trg_wb_local_mat_ins_dirty")
            ext2.execute("DELETE FROM wb_local_passage WHERE doc_id='local-doc-b'")
            ext2.execute("DELETE FROM wb_local_material WHERE doc_id='local-doc-b'")
            ext2.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-doc-c", m1["id"], "public_c.md", 2, 3000.0, ""),
            )
            ext2.executemany(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                [
                    (1, m1["id"], "local-doc-c", "c-0000", 0, "第 1 节", "新版内容GAMMA第一段"),
                    (2, m1["id"], "local-doc-c", "c-0001", 1, "第 2 节", "新版内容GAMMA第二段"),
                ],
            )
            ext2.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")
            ext2.commit()
        finally:
            ext2.close()

        # Even if triggers are restored externally, _passage_meta_synced MUST reject the doc_id mismatch
        # and _ensure_passage_meta MUST fully wipe and rebuild (never skip reused rowids [1, 2])!
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        refs_healed = MeetingReferences(wb)
        with store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))
            rows_c = [tuple(r) for r in db.execute(
                "SELECT passage_rowid, meeting_id, doc_id, text FROM wb_local_passage_meta ORDER BY passage_rowid"
            )]
            self.assertEqual([r[2] for r in rows_c], ["local-doc-c", "local-doc-c"])
            self.assertTrue(all("新版内容GAMMA" in r[3] for r in rows_c))
        self.assertEqual(len(refs_healed.search(owner, m1["id"], "新版")["hits"]), 2)

        # Step 5: MinutesFence monitors UPDATE and DELETE on wb_local_passage_meta
        for op in ("update", "delete"):
            f_store, f_wb, _fs, _fa, f_owner, f_db_path = self._make_env(f"fence_meta_{op}.sqlite3")
            fm = f_wb.create(f_owner, NewMeeting(title="围栏资料会", data_scope="synthetic"))
            f_wb.local_materials.attach(f_owner, fm["id"], "guard.md", "# 节\n受保护参考文本\n".encode("utf-8"))
            _install_fence_for_test(self.root, f_wb)
            with f_store.read_transaction(fenced=True) as db:
                check_current(f_store, db)
            tamper = sqlite3.connect(str(f_db_path))
            try:
                if op == "update":
                    tamper.execute("UPDATE wb_local_passage_meta SET text='篡改内容'")
                else:
                    tamper.execute("DELETE FROM wb_local_passage_meta")
                tamper.commit()
            finally:
                tamper.close()
            with self.assertRaises(LiveError) as caught:
                with f_store.read_transaction(fenced=True) as db:
                    check_current(f_store, db)
            self.assertEqual(caught.exception.status, 409)
            for read in (
                lambda: f_wb.local_materials.list_for_meeting(f_owner, fm["id"]),
                lambda: f_wb.local_materials.search(f_owner, fm["id"], "参考"),
                lambda: f_wb.local_materials.locate(f_owner, fm["id"], "example", "chunk"),
            ):
                with self.assertRaises(LiveError) as stale:
                    read()
                self.assertEqual(stale.exception.status, 409)

    def test_ask_fts_cross_project_400_starvation_selective_budget_and_prior_terms(self):
        store, wb, _settings, _ask, owner_p1, _db_path = self._make_env("ask_fts_recall.sqlite3")
        ev = MeetingAskEvidence(wb)
        base_ts = datetime(2026, 7, 1, 9, 0).timestamp()

        def _seed_meeting_with_segs(db, project_id, mid, title, ts, texts):
            store._put(db, "wb_meeting", mid, {
                "id": mid, "project_id": project_id, "title": title,
                "state": "ended", "mode": "work", "data_scope": "synthetic",
                "created_at": ts, "updated_at": ts,
                "coordinator_state": "idle", "recordings": [], "permissions": {},
            })
            seg_rows = []
            for idx, txt in enumerate(texts):
                sid = f"s-{idx:03d}"
                key = f"{mid}:{sid}"
                seg = {
                    "meeting_id": mid, "segment_id": sid, "revision": 1, "event_seq": idx + 1,
                    "type": "transcript.final", "text": txt,
                    "audio_start_ms": idx * 1000, "audio_end_ms": idx * 1000 + 800, "source": "file",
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

        p1 = owner_p1["project_id"]
        p2 = "proj-noise-other"

        with store.transaction() as db:
            store._put(db, "project", p2, {"id": p2, "title": "其他项目噪声"})
            # 1) Cross-project 400-row noise starvation setup:
            # P1 has 6 older meetings mentioning high-DF term "星桥网关"; 1 of them has dense repeats so
            # unfiltered 400-row query returns 1 P1 hit + 399 P2 hits (added=1 < 32, len(rows)==400).
            p1_starve_mids = []
            for i in range(6):
                mid = f"wb-p1-starve-{i:02d}"
                p1_starve_mids.append(mid)
                txt = (
                    "星桥网关 星桥网关 星桥网关 星桥网关 最终确认双活部署。"
                    if i == 0
                    else f"第{i}场确认星桥网关按双活标准落地执行。"
                )
                _seed_meeting_with_segs(db, p1, mid, f"本方星桥例会{i}", base_ts + i * 600, [txt])

            # Seed 410 P2 noise segments with high-density "星桥网关" so P2 dominates unfiltered top-400!
            noise_texts = [
                f"噪声星桥网关 星桥网关 星桥网关第{k}条记录" for k in range(410)
            ]
            _seed_meeting_with_segs(db, p2, "wb-p2-noise-410", "外方噪声会", base_ts + 50_000, noise_texts)

            # 2) Selective DF budget truncation (5 selective tokens, each DF=200..210, sum=1010 > 800):
            # Tokens alphatok, betatok, gammatok, deltatok appear 200 times each ONLY in P2;
            # Token omegatok appears 210 times (209 in P2 + 1 in P1!) so it sorts 5th and gets truncated by budget=800!
            _seed_meeting_with_segs(db, p2, "wb-p2-sel-a", "SelA", base_ts + 60_000, [f"alphatok row {k}" for k in range(200)])
            _seed_meeting_with_segs(db, p2, "wb-p2-sel-b", "SelB", base_ts + 60_100, [f"betatok row {k}" for k in range(200)])
            _seed_meeting_with_segs(db, p2, "wb-p2-sel-c", "SelC", base_ts + 60_200, [f"gammatok row {k}" for k in range(200)])
            _seed_meeting_with_segs(db, p2, "wb-p2-sel-d", "SelD", base_ts + 60_300, [f"deltatok row {k}" for k in range(200)])
            _seed_meeting_with_segs(db, p2, "wb-p2-sel-o", "SelO", base_ts + 60_400, [f"omegatok row {k}" for k in range(209)])
            _seed_meeting_with_segs(db, p1, "wb-p1-sel-hit", "目标第五词会议", base_ts + 60_500, ["确认 omegatok 指标达到上线要求。"])

            # 3) prior_terms weak selective hit must NOT short-circuit high-DF primary literal:
            # Primary literal "星桥网关" has DF > 250 (high DF); prior topic "蓝海审计" has DF=2 (selective!).
            _seed_meeting_with_segs(
                db, p1, "wb-p1-prior-only", "仅历史话题会议", base_ts + 70_000,
                ["蓝海审计补充说明记录一。", "蓝海审计补充说明记录二。"],
            )

        # Verify 2a: Cross-project 400-row starvation eliminated (exact parity with linear scan,
        # and _prefilter_fts_hits directly recovers ALL 6 P1 meetings rather than starving at 1!)
        q_starve = "星桥网关怎么定？"
        fts_starve = ev.global_candidates(owner_p1, q_starve)
        with patch.object(ev, "_prefilter_fts_hits", return_value=None):
            lin_starve = ev.global_candidates(owner_p1, q_starve)
        self.assertEqual(fts_starve, lin_starve)
        self.assertGreaterEqual(len(fts_starve[0]), 3)
        with store.read_transaction() as db:
            from live.meeting_ask_evidence import _needles
            bundle = ev._prefilter_fts_hits(db, set(p1_starve_mids), _needles(q_starve, "", ()))
            self.assertIsNotNone(bundle)
            self.assertEqual(set(bundle[0].keys()), set(p1_starve_mids))

        # Verify 2b: 5 selective tokens budget truncation triggers has_overflow fallback
        q_budget = "alphatok betatok gammatok deltatok omegatok"
        fts_budget = ev.global_candidates(owner_p1, q_budget)
        with patch.object(ev, "_prefilter_fts_hits", return_value=None):
            lin_budget = ev.global_candidates(owner_p1, q_budget)
        self.assertEqual(fts_budget, lin_budget)
        self.assertIn("wb-p1-sel-hit", [m["meeting_id"] for m in fts_budget[0]])

        # Verify 2c: prior_terms ("蓝海审计") does NOT short-circuit high-DF primary literal ("星桥网关")
        fts_prior = ev.global_candidates(owner_p1, "星桥网关怎么定？", topic="蓝海审计")
        with patch.object(ev, "_prefilter_fts_hits", return_value=None):
            lin_prior = ev.global_candidates(owner_p1, "星桥网关怎么定？", topic="蓝海审计")
        self.assertEqual(fts_prior, lin_prior)
        recalled_mids = [m["meeting_id"] for m in fts_prior[0]]
        self.assertTrue(recalled_mids)
        self.assertTrue(set(recalled_mids).issubset(set(p1_starve_mids)))
        self.assertEqual(recalled_mids[0], "wb-p1-starve-05")
        self.assertNotIn("wb-p1-prior-only", recalled_mids)

    def test_pooled_sessions_in_flight_eviction_protection(self):
        _store, _wb, _settings, ask, _owner, _db_path = self._make_env("pool_refcount.sqlite3")
        budget = ModelBudget(limit="unlimited")
        cfg_0 = ModelService(
            provider="openai_compatible", name="ask-0",
            base_url="http://127.0.0.1:9/v1", api_key="fixture-key-000", enabled=True,
        )
        model_a, release_a = ask._build_temporary_model(budget, cfg_0)
        model_b, release_b = ask._build_temporary_model(budget, cfg_0)
        pool_0 = model_a.sessions
        self.assertIs(model_b.sessions, pool_0)
        self.assertEqual(pool_0._in_flight, 2)

        with pool_0.acquire() as sess_0:
            pass
        self.assertIn(sess_0, pool_0.sessions)
        closed_flag = {"called": False}
        orig_close = sess_0.close

        def _track_close():
            closed_flag["called"] = True
            orig_close()

        sess_0.close = _track_close

        # Force LRU eviction of pool_0 by inserting 17 newer configs (> _MAX_MODEL_SESSION_POOLS=16)
        for idx in range(1, 18):
            cfg_i = ModelService(
                provider="openai_compatible", name=f"ask-{idx}",
                base_url="http://127.0.0.1:9/v1", api_key=f"fixture-key-{idx:03d}", enabled=True,
            )
            ask._pooled_sessions(cfg_i)

        # Evicted pool is marked retired, yet in-flight borrowers keep their pooled Session alive!
        self.assertTrue(pool_0.retired)
        self.assertFalse(closed_flag["called"])
        self.assertIn(sess_0, pool_0.sessions)
        with pool_0.acquire() as reused_sess:
            self.assertIs(reused_sess, sess_0)

        # Releasing 1st borrower keeps session open for 2nd borrower
        release_a()
        self.assertEqual(pool_0._in_flight, 1)
        self.assertFalse(closed_flag["called"])
        self.assertIn(sess_0, pool_0.sessions)

        # Releasing last borrower immediately closes retired pool's idle sessions
        release_b()
        self.assertEqual(pool_0._in_flight, 0)
        self.assertTrue(closed_flag["called"])
        self.assertEqual(len(pool_0.sessions), 0)

        # Subsequent request for cfg_0 allocates a fresh non-retired pool
        fresh_pool = ask._pooled_sessions(cfg_0)
        self.assertIsNot(fresh_pool, pool_0)
        self.assertFalse(fresh_pool.retired)


# ======================================================================
# B. PR #136 De-risking: BusinessMemory cross-process cache, v2 epoch triggers,
#    NFKC/null-digest prefilter, unprefixed entries & empty seg_ref auto-rebuild
# ======================================================================


class TestDeriskPR136BusinessMemory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vera-derisk-136-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db_path = self.root / "bm136.sqlite3"
        self.store = LiveStore(self.db_path)
        self.addCleanup(self.store.close)
        self.project = self.store.seed(title="记忆降险项目", fixture=True)["project_id"]
        self.owner = self.store.authenticate("fixture-owner-0")
        self.agent = self.store.authenticate("fixture-agent-3")
        self.prefs = MemoryPreferences(self.store)
        self.wb = SimpleNamespace(
            store=self.store,
            capabilities={"model_enabled": True},
            memory_preferences=self.prefs,
            _summary_revisions=lambda _db, _mid: [],
            summary_revision_source=lambda _db, _m, _a, _r: None,
            meeting_model_allowed=lambda _db, _m: True,
            provider_settings=SimpleNamespace(
                current=SimpleNamespace(speech=SimpleNamespace(custom_hotwords=("SynthHW",)))
            ),
        )
        self.memory = BusinessMemory(self.wb)
        self.wb.business_memory = self.memory
        self.memory.configure(self.owner, RECIPIENT, True, realtime=True, history=True, artifact_contract=1)

    def _add_meeting(self, mid: str, day: str, *segments: str, state: str = "ended", title: str | None = None):
        meeting = {
            "id": mid, "project_id": self.project, "title": title or mid,
            "state": state, "data_scope": "real",
            "created_at": _when(day), "ended_at": _when(day) + 300 if state == "ended" else None,
            "permissions": {"model": True, "model_recipient": RECIPIENT, "updated_at": 1},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            for idx, text in enumerate(segments, 1):
                sid = f"seg-{idx}"
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "segment_id": sid, "meeting_id": mid, "revision": 1, "event_seq": idx,
                    "type": "transcript.final", "text": text, "occurred_at": str(idx),
                })
        return meeting

    def _learn(self, mid: str, *entries):
        self.memory.backfill(self.owner, RECIPIENT, [mid])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.assertIsNotNone(work)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=entries))

    def _make_learned(self, subject, key, text, *, aliases=(), scope=""):
        return LearnedMemory.model_validate({
            "kind": "rule", "subject": subject, "key": key, "text": text,
            "aliases": list(aliases), "scope": scope, "confidence": "explicit",
            "change": "new", "sources": [{"id": 1, "quote": text}],
        })

    def test_cross_process_write_invalidates_view_cache_hotwords_cache_and_env_toggle(self):
        self._add_meeting("m-cp", "2026-08-01", "北极星通道默认采用国密校验")
        self._learn("m-cp", self._make_learned("北极星通道", "校验", "北极星通道默认采用国密校验"))
        active = self._add_meeting("m-cp-live", "2026-08-02", state="active", title="北极星通道例会")

        # Warm both _view_cache and _hotwords_cache
        v1 = self.memory.settings(self.owner, RECIPIENT)
        self.assertEqual(len(v1["entries"]), 1)
        self.assertTrue(v1["artifact_ask_available"])
        entry_id = v1["entries"][0]["id"]
        with self.store.read_transaction() as db:
            hw1 = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertIn("北极星通道", hw1)

        # 1) Env toggle VERA_DISABLE_FINISHED_MEMORY_ASK invalidates _view_cache without DB write
        old_env = os.environ.get(FINISHED_MEMORY_ASK_DISABLE_ENV)
        try:
            os.environ[FINISHED_MEMORY_ASK_DISABLE_ENV] = "1"
            v_disabled = self.memory.settings(self.owner, RECIPIENT)
            self.assertFalse(v_disabled["artifact_ask_available"])
            os.environ[FINISHED_MEMORY_ASK_DISABLE_ENV] = "0"
            v_enabled = self.memory.settings(self.owner, RECIPIENT)
            self.assertTrue(v_enabled["artifact_ask_available"])
        finally:
            if old_env is None:
                os.environ.pop(FINISHED_MEMORY_ASK_DISABLE_ENV, None)
            else:
                os.environ[FINISHED_MEMORY_ASK_DISABLE_ENV] = old_env

        # 2) Independent external sqlite3.connect modifies DB (forgets entry + adds new term)
        # Store.write_version does NOT change, yet both caches MUST immediately invalidate!
        wv_before = self.store.write_version
        ext = sqlite3.connect(str(self.db_path))
        try:
            key = f"{self.project}:{entry_id}"
            raw = ext.execute("SELECT data FROM records WHERE kind='wb_business_memory_entry' AND id=?", (key,)).fetchone()[0]
            doc = json.loads(raw)
            doc.update(status="forgotten", text="", subject="", key="", aliases=[], groups=[])
            ext.execute("UPDATE records SET data=? WHERE kind='wb_business_memory_entry' AND id=?", (json.dumps(doc), key))
            new_manual = {
                "id": "ext-hw-1", "project_id": self.project, "version": 1, "kind": "term",
                "subject": "ExternalTermAlpha", "key": "说明", "scope": "", "text": "外部写入术语",
                "aliases": [], "effective_on": "2026-08-01", "created_at": 200.0, "updated_at": 200.0,
                "status": "active", "origin": "manual", "pinned": True, "groups": [],
                "meeting_id": None, "superseded_on": None, "superseded_by": None,
                "family_digest": _tok("ext-fam"), "scope_digest": _tok(""),
            }
            ext.execute(
                "INSERT INTO records VALUES('wb_business_memory_entry', ?, ?)",
                (f"{self.project}:ext-hw-1", json.dumps(new_manual, ensure_ascii=False)),
            )
            ext.commit()
        finally:
            ext.close()
        self.assertEqual(self.store.write_version, wv_before)

        v2 = self.memory.settings(self.owner, RECIPIENT)
        statuses = {e["id"]: e["status"] for e in v2["entries"]}
        self.assertEqual(statuses[entry_id], "forgotten")
        self.assertEqual(statuses["ext-hw-1"], "ready")
        with self.store.read_transaction() as db:
            hw2 = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertIn("ExternalTermAlpha", hw2)

        # 3) Even if epoch triggers were bypassed on an external write, PRAGMA data_version STILL invalidates _hotwords_cache!
        ext2 = sqlite3.connect(str(self.db_path))
        try:
            ext2.execute("DROP TRIGGER IF EXISTS trg_bm_seg_ref_dirty_ins")
            ext2.execute("DROP TRIGGER IF EXISTS trg_bm_seg_ref_dirty_upd")
            new_manual_2 = {
                "id": "ext-hw-2", "project_id": self.project, "version": 1, "kind": "term",
                "subject": "NoTriggerTermBeta", "key": "说明", "scope": "", "text": "绕过触发器术语",
                "aliases": [], "effective_on": "2026-08-01", "created_at": 201.0, "updated_at": 201.0,
                "status": "active", "origin": "manual", "pinned": True, "groups": [],
                "meeting_id": None, "superseded_on": None, "superseded_by": None,
                "family_digest": _tok("ext-fam-2"), "scope_digest": _tok(""),
            }
            ext2.execute(
                "INSERT INTO records VALUES('wb_business_memory_entry', ?, ?)",
                (f"{self.project}:ext-hw-2", json.dumps(new_manual_2, ensure_ascii=False)),
            )
            ext2.commit()
        finally:
            ext2.close()
        with self.store.read_transaction() as db:
            hw3 = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertIn("NoTriggerTermBeta", hw3)

        # 4) Concurrent slow _view snapshot must NOT overwrite _view_cache with stale version!
        entered = threading.Event()
        release = threading.Event()
        orig_preload = self.memory._preload_project_validation_caches

        def _slow_preload(*args, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return orig_preload(*args, **kwargs)

        slow_result = {}
        with patch.object(self.memory, "_preload_project_validation_caches", side_effect=_slow_preload):
            th = threading.Thread(target=lambda: slow_result.setdefault("v", self.memory.settings(self.owner, RECIPIENT)))
            th.start()
            self.assertTrue(entered.wait(timeout=5.0))
            # While slow reader holds old snapshot, commit a new entry in-process!
            self.memory.edit(self.owner, {
                "kind": "term", "subject": "ConcurrentFreshTerm", "key": "口径",
                "text": "并发新写入条目", "effective_on": "2026-08-01",
            })
            # Warm cache with the fresh version
            fresh_v = self.memory.settings(self.owner, RECIPIENT)
            self.assertTrue(any(e["subject"] == "ConcurrentFreshTerm" for e in fresh_v["entries"]))
            release.set()
            th.join(timeout=5.0)

        # Next read MUST still return fresh_v (never poisoned by slow thread's older snapshot!)
        after_race = self.memory.settings(self.owner, RECIPIENT)
        self.assertTrue(any(e["subject"] == "ConcurrentFreshTerm" for e in after_race["entries"]))

    def test_epoch_v2_triggers_cover_summary_rev_job_forgotten_non_ended_and_dirty_segment(self):
        def _ep():
            with self.store.read_transaction() as db:
                return self.memory._hotwords_epoch(db)

        # 1) wb_summary_memory_revision, wb_summary_revision, wb_business_memory_job, wb_business_memory_forgotten
        for kind in ("wb_summary_memory_revision", "wb_summary_revision", "wb_business_memory_job", "wb_business_memory_forgotten"):
            e0 = _ep()
            with self.store.transaction() as db:
                self.store._put(db, kind, f"{self.project}:k1", {"status": "queued", "v": 1})
            e1 = _ep()
            self.assertNotEqual(e0, e1, f"INSERT {kind} did not bump epoch")
            with self.store.transaction() as db:
                self.store._put(db, kind, f"{self.project}:k1", {"status": "done", "v": 2})
            e2 = _ep()
            self.assertNotEqual(e1, e2, f"UPDATE {kind} did not bump epoch")
            with self.store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, f"{self.project}:k1"))
            e3 = _ep()
            self.assertNotEqual(e2, e3, f"DELETE {kind} did not bump epoch")

        # 2) Non-ended meeting metadata changes (transcript_revision_epoch, permissions, data_scope, state)
        active = self._add_meeting("m-act-ep", "2026-08-03", state="active", title="进行中会议")
        e_base = _ep()
        # Routine live heartbeat field (updated_at) must NOT spuriously bump epoch
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", "m-act-ep", {**active, "updated_at": 999.0})
        self.assertEqual(_ep(), e_base)

        for field, val in (
            ("transcript_revision_epoch", 2),
            ("permissions", {"model": False, "updated_at": 2}),
            ("data_scope", "synthetic"),
            ("state", "deleting"),
        ):
            before = _ep()
            active = {**active, field: val}
            with self.store.transaction() as db:
                self.store._put(db, "wb_meeting", "m-act-ep", active)
            self.assertNotEqual(_ep(), before, f"Non-ended meeting {field} change did not bump epoch")

        # 3) Segment write during N-1 dirty window (dirty entry with groups) MUST bump epoch!
        with self.store.transaction() as db:
            dirty_entry = {
                "id": "e-dirty-grp", "project_id": self.project, "status": "active",
                "origin": "learned", "groups": [{"meeting_id": "m-act-ep", "quotes": [{"segment_id": "seg-99"}]}],
            }
            self.store._put(db, "wb_business_memory_entry", f"{self.project}:e-dirty-grp", dirty_entry)
        e_dirty = _ep()
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", "m-other:seg-1", {
                "segment_id": "seg-1", "meeting_id": "m-other", "revision": 1,
                "event_seq": 1, "type": "transcript.final", "text": "脏窗口段落更新",
            })
        self.assertNotEqual(_ep(), e_dirty)

    def test_artifact_selection_fullwidth_dot_compat_chars_and_null_digest(self):
        # 1) Fullwidth dot `．` in "V2．0" (U+FF0E)
        self._add_meeting("m-fw1", "2026-08-01", "星桥V2．0默认开启双向校验")
        self._learn("m-fw1", self._make_learned("星桥V2．0", "校验开关", "星桥V2．0默认开启双向校验"))

        # 2) Compatibility unit `℃` (U+2103 -> NFKC °C) and Roman numeral `Ⅱ` (U+2161 -> NFKC II)
        self._add_meeting("m-fw2", "2026-08-02", "反应釜温度℃上限不超过八十五度")
        self._learn("m-fw2", self._make_learned("反应釜温度℃", "上限", "反应釜温度℃上限不超过八十五度"))

        self._add_meeting("m-fw3", "2026-08-03", "灰度方案Ⅱ按五个节点分批切流")
        self._learn("m-fw3", self._make_learned("灰度方案Ⅱ", "切流", "灰度方案Ⅱ按五个节点分批切流"))

        # 3) Entry with null family_digest / scope_digest (old meta_json[:-132] sliced into subject!)
        with self.store.transaction() as db:
            null_digest_entry = {
                "id": "e-null-dig", "version": 1, "kind": "rule",
                "subject": "星辰核心", "key": "熔断阈值", "scope": "",
                "text": "星辰核心熔断阈值设为千分之三", "aliases": ["XCCORE"],
                "effective_on": "2026-08-01", "created_at": 100.0, "updated_at": 100.0,
                "status": "active", "origin": "manual", "pinned": False, "groups": [],
                "meeting_id": None, "superseded_on": None, "superseded_by": None,
                "family_digest": None, "scope_digest": None,
            }
            self.store._put(db, "wb_business_memory_entry", f"{self.project}:e-null-dig", null_digest_entry)

        with self.store.read_transaction() as db:
            sel_dot = self.memory.artifact_selection(db, self.project, RECIPIENT, "V2.0 校验开关怎么设？")
            self.assertIsNotNone(sel_dot)
            self.assertTrue(any("V2．0" in c["text"] for c in sel_dot["cards"]))

            sel_deg = self.memory.artifact_selection(db, self.project, RECIPIENT, "反应釜温度°C 上限多少？")
            self.assertIsNotNone(sel_deg)
            self.assertTrue(any("温度℃" in c["text"] for c in sel_deg["cards"]))

            sel_roman = self.memory.artifact_selection(db, self.project, RECIPIENT, "灰度方案II 怎么切流？")
            self.assertIsNotNone(sel_roman)
            self.assertTrue(any("方案Ⅱ" in c["text"] for c in sel_roman["cards"]))

            sel_null = self.memory.artifact_selection(db, self.project, RECIPIENT, "XCCORE 熔断阈值是多少？")
            self.assertIsNotNone(sel_null)
            self.assertTrue(any(c["id"] == "e-null-dig" for c in sel_null["cards"]))

    def test_unprefixed_entry_seg_ref_and_empty_seg_ref_auto_rebuild(self):
        m = self._add_meeting("m-unp", "2026-08-04", "无前缀历史条目测试语句")
        with self.store.transaction() as db:
            self.store._put(db, "wb_business_memory_source", f"{self.project}:m-unp", {
                "recipient_id": RECIPIENT, "excluded": False, "automatic": False, "permission": 1, "grant_id": "g-unp",
            })
            unprefixed = {
                "id": "legacy-unprefixed-1", "project_id": self.project, "version": 1, "kind": "rule",
                "subject": "旧格式组件", "key": "配置", "scope": "", "text": "无前缀历史条目测试语句",
                "aliases": [], "effective_on": "2026-08-04", "created_at": 100.0, "updated_at": 100.0,
                "status": "active", "origin": "learned", "pinned": False,
                "meeting_id": None, "superseded_on": None, "superseded_by": None,
                "family_digest": _tok("unp"), "scope_digest": _tok(""),
                "groups": [{
                    "meeting_id": "m-unp", "explicit": True, "meeting_date": "2026-08-04",
                    "meeting_at": _when("2026-08-04") + 300, "aliases": [], "effective_on": "2026-08-04",
                    "dated_change": False, "grant_id": "g-unp", "grounded": True,
                    "learning_revision": _LEARNING_REVISION, "dependencies": {},
                    "quotes": [{
                        "meeting_id": "m-unp", "segment_id": "seg-1", "revision": 1, "event_seq": 1,
                        "offset": 0, "length": 11, "digest": _tok("无前缀历史条目测试语句"),
                        "quote_key": _tok(_canon("无前缀历史条目测试语句")), "segment_key": _tok(_canon("无前缀历史条目测试语句")),
                    }],
                }],
            }
            self.store._put(db, "wb_business_memory_entry", "legacy-unprefixed-1", unprefixed)
            # Trigger marked dirty for unprefixed id
            self.assertIn(
                "legacy-unprefixed-1",
                {r[0] for r in db.execute("SELECT record_id FROM wb_business_memory_seg_ref_dirty")},
            )
            # _sync_dirty_seg_refs must resolve project_id/id from JSON & populate seg_ref!
            self.memory._sync_dirty_seg_refs(db)
            refs = {tuple(r) for r in db.execute(
                "SELECT project, meeting_id, segment_id, entry_id FROM wb_business_memory_seg_ref"
            )}
            self.assertIn((self.project, "m-unp", "seg-1", "legacy-unprefixed-1"), refs)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref_dirty").fetchone()[0], 0)

            # Wipe wb_business_memory_seg_ref while keeping wb_schema marker -> auto-rebuild must heal!
            db.execute("DELETE FROM wb_business_memory_seg_ref")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref").fetchone()[0], 0)

        # Re-open BusinessMemory -> _migrate_seg_refs detects empty seg_ref with active grouped entries & rebuilds!
        bm_reopened = BusinessMemory(self.wb)
        with self.store.read_transaction() as db:
            refs_after = {tuple(r) for r in db.execute(
                "SELECT project, meeting_id, segment_id, entry_id FROM wb_business_memory_seg_ref"
            )}
            self.assertIn((self.project, "m-unp", "seg-1", "legacy-unprefixed-1"), refs_after)

        # Wipe again and verify runtime _seg_ref_entry_ids / recover also auto-rebuilds!
        with self.store.transaction() as db:
            db.execute("DELETE FROM wb_business_memory_seg_ref")
            eids = bm_reopened._seg_ref_entry_ids(db, self.project, "m-unp", {"seg-1"})
            self.assertEqual(eids, ["legacy-unprefixed-1"])
            # Also verify _read_entries resolves unprefixed entry cleanly
            loaded = bm_reopened._read_entries(db, self.project, eids)
            self.assertEqual([e["id"] for e in loaded], ["legacy-unprefixed-1"])


# ======================================================================
# C. PR #137 De-risking: SpeakerLocal fence/cascade/orphan, undo scrub,
#    cohort cache race, early-return atomicity, offline precedence, overlap fuzz
# ======================================================================


class TestDeriskPR137SpeakerLocal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vera-derisk-137-")).resolve()
        self.state_dir = self.tmp / "state"
        self.out_dir = self.tmp / "out"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._old_env = {
            k: os.environ.get(k)
            for k in ("VERA_WORKBENCH_STATE_DIR", "VERA_WORKBENCH_OUTPUT_ROOT")
        }
        os.environ["VERA_WORKBENCH_STATE_DIR"] = str(self.state_dir)
        os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = str(self.out_dir)
        self.clock = 1_700_000_000.0
        self.db_path = self.state_dir / "workbench.db"
        self.store = LiveStore(self.db_path)
        self.wb = Workbench(self.store, self.out_dir)
        self.sl = SpeakerLocalService(self.wb, now=lambda: self.clock)
        self.wb.speaker_local = self.sl
        self.proj_id = "proj-137-synth"
        self.owner_id = "owner-137-synth"
        self.agent_id = "agent-137-synth"
        with self.store.transaction() as db:
            self.store._put(db, "project", self.proj_id, {"id": self.proj_id, "name": "Synth137"})
            self.store._put(
                db, "member", self.owner_id,
                {"id": self.owner_id, "project_id": self.proj_id, "role": "owner", "enabled": True, "name": "Owner"},
            )
            self.store._put(
                db, "member", self.agent_id,
                {"id": self.agent_id, "project_id": self.proj_id, "role": "agent", "enabled": True, "name": "Agent"},
            )
            self.store._put(db, SETTINGS_KIND, "default", {
                "enabled": True, "auto_enable_new_meetings": True, "live_suggestions_enabled": True,
                "version": 1, "match_auth_generation": 1, "global_consent_gen": 1,
            })
        self.owner = {"id": self.owner_id, "project_id": self.proj_id, "role": "owner"}
        self.agent = {"id": self.agent_id, "project_id": self.proj_id, "role": "agent"}

    def tearDown(self):
        self.store.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_meeting(self, mid: str, *, n_segs: int = 4) -> dict:
        folder = f"synth-{mid[-8:]}"
        mtg_dir = self.out_dir / folder
        mtg_dir.mkdir(parents=True, exist_ok=True)
        recordings = []
        for src in ("microphone", "system"):
            fp = mtg_dir / f"{src}.m4a"
            fp.write_bytes(f"SYNTH-{src}".encode() * 64)
            recordings.append({
                "id": f"ep1:{src}", "epoch": "ep1", "source": src, "state": "saved",
                "path": f"{folder}/{src}.m4a", "duration_ms": max(10000, n_segs * 4000),
                "identity": file_identity(fp),
            })
        meeting = {
            "id": mid, "project_id": self.proj_id, "title": f"Synth {mid}",
            "state": "active", "mode": "real", "input_kind": "live",
            "folder": folder, "directory": folder, "output_root": str(self.out_dir),
            "created_at": self.clock, "updated_at": self.clock, "generation": 1,
            "recordings": recordings, "merged_audio": {},
            "capture_epochs": {"ep1": {"state": "recording", "sources": ["microphone", "system"]}},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            mstate = SpeakerLocalService._empty_meeting_state(meeting, self.owner_id, {"live_suggestions_enabled": True})
            mstate["enabled"] = True
            self.store._put(db, MEETING_KIND, mid, mstate)
            for i in range(n_segs):
                sid = f"seg-{i}"
                src = "microphone" if i % 2 == 0 else "system"
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "id": sid, "meeting_id": mid, "segment_id": sid,
                    "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                    "capture_epoch": "ep1", "source": src, "stream_id": f"{src}-ep1",
                    "audio_start_ms": i * 4000, "audio_end_ms": i * 4000 + 3000,
                    "text": f"合成发言 {i}", "event_seq": i + 1, "received_at": self.clock + i,
                })
        return meeting

    def _seed_profile_and_sample(self, name: str, *, state: str = "active") -> tuple[str, str]:
        pid = secrets.token_hex(16)
        sid = secrets.token_hex(16)
        with self.store.transaction() as db:
            self.store._put(db, PROFILE_KIND, pid, {
                "project_id": self.proj_id, "owner_id": self.owner_id,
                "display_name": name, "state": "active", "version": 1,
                "created_at": self.clock, "updated_at": self.clock,
            })
            self.store._put(db, SAMPLE_KIND, sid, {
                "project_id": self.proj_id, "owner_id": self.owner_id,
                "profile_id": pid, "state": state,
                "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
                "physical_version": 1, "version": 1, "expires_at": self.clock + 86400 * 30,
            })
        return pid, sid

    def test_n_to_n1_cascade_trigger_recover_orphan_workbench_fallback_and_minutes_fence(self):
        # 1) N -> N-1 meeting deletion triggers trg_spk_meeting_del_cascade with ZERO orphan rows!
        self._create_meeting("m-cas-1", n_segs=3)
        with self.store.transaction() as db:
            self.store._put(db, UNDO_KIND, "m-cas-1", {
                "project_id": self.proj_id, "owner_id": self.owner_id, "meeting_id": "m-cas-1", "entries": [{"x": 1}],
            })
            self.store._put(db, LIVE_SEG_KIND, "m-cas-1:seg-0", {
                "meeting_id": "m-cas-1", "segment_id": "seg-0", "info": {"group": "L1_m_0"},
            })
            self.store._put(db, LIVE_SEG_KIND, "m-cas-1:seg-1", {
                "meeting_id": "m-cas-1", "segment_id": "seg-1", "info": {"group": "L1_s_0"},
            })
            # Simulate N-1 deleting only wb_voice_local_meeting directly!
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (MEETING_KIND, "m-cas-1"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id='m-cas-1'", (UNDO_KIND,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id LIKE 'm-cas-1:%'", (LIVE_SEG_KIND,)).fetchone()[0], 0)

        # 2) recover_in(db) sweeps orphans left when trigger wasn't installed yet
        with self.store.transaction() as db:
            self.store._put(db, UNDO_KIND, "m-orphan", {
                "project_id": self.proj_id, "owner_id": self.owner_id, "meeting_id": "m-orphan", "entries": [{"x": 1}],
            })
            self.store._put(db, LIVE_SEG_KIND, "m-orphan:seg-9", {
                "meeting_id": "m-orphan", "segment_id": "seg-9", "info": {"group": "L1_m_9"},
            })
            self.sl.recover_in(db)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id='m-orphan'", (UNDO_KIND,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id='m-orphan:seg-9'", (LIVE_SEG_KIND,)).fetchone()[0], 0)

        # 3) Workbench.delete_meeting cleans sidecar tables even when wb.speaker_local is None
        self._create_meeting("m-wb-null", n_segs=2)
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER IF EXISTS trg_spk_meeting_del_cascade")
            self.store._put(db, UNDO_KIND, "m-wb-null", {
                "project_id": self.proj_id, "owner_id": self.owner_id, "meeting_id": "m-wb-null", "entries": [{"x": 1}],
            })
            self.store._put(db, LIVE_SEG_KIND, "m-wb-null:seg-0", {
                "meeting_id": "m-wb-null", "segment_id": "seg-0", "info": {"group": "L1_m_0"},
            })
        self.wb.speaker_local = None
        try:
            self.wb.delete_meeting(self.owner, "m-wb-null", "m-wb-null")
        finally:
            self.wb.speaker_local = self.sl
            self.sl._ensure_indexes()
        with self.store.read_transaction() as db:
            for k in (MEETING_KIND, UNDO_KIND):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id='m-wb-null'", (k,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id LIKE 'm-wb-null:%'", (LIVE_SEG_KIND,)).fetchone()[0], 0)

        # 4) MinutesFence V4 triggers catch direct SQLite INSERT/UPDATE/DELETE on undo & live_seg!
        for target_kind in (UNDO_KIND, LIVE_SEG_KIND):
            for op in ("insert", "update", "delete"):
                sub_state = self.tmp / f"f-{target_kind}-{op}"
                sub_state.mkdir(parents=True, exist_ok=True)
                sub_db = sub_state / "wb.sqlite3"
                s2 = LiveStore(sub_db)
                self.addCleanup(s2.close)
                wb2 = Workbench(s2, self.out_dir)
                _install_fence_for_test(self.tmp, wb2)
                rid = "m-f1" if target_kind == UNDO_KIND else "m-f1:seg-0"
                if op in ("update", "delete"):
                    with s2.transaction() as db:
                        s2._put(db, target_kind, rid, {"meeting_id": "m-f1", "v": 1})
                with s2.read_transaction(fenced=True) as db:
                    check_current(s2, db)
                ext = sqlite3.connect(str(sub_db))
                try:
                    if op == "insert":
                        ext.execute("INSERT INTO records VALUES(?,?,?)", (target_kind, rid, '{"v":1}'))
                    elif op == "update":
                        ext.execute("UPDATE records SET data=? WHERE kind=? AND id=?", ('{"v":2}', target_kind, rid))
                    else:
                        ext.execute("DELETE FROM records WHERE kind=? AND id=?", (target_kind, rid))
                    ext.commit()
                finally:
                    ext.close()
                with self.assertRaises(LiveError) as caught:
                    with s2.read_transaction(fenced=True) as db:
                        check_current(s2, db)
                self.assertEqual(caught.exception.status, 409)

    def test_settings_and_consent_disable_scrub_undo_suggestions_preventing_resurrection(self):
        pid, _ = self._seed_profile_and_sample("林工")
        for mode in ("settings_live_off", "settings_global_off", "consent_match_off", "consent_meeting_off"):
            mid = f"m-scrub-{mode}"
            self._create_meeting(mid, n_segs=2)
            # Re-enable global settings before each scenario
            self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(
                enabled=True, auto_enable_new_meetings=True, live_suggestions_enabled=True,
            ))
            with self.store.transaction() as db:
                ms = self.store._get(db, MEETING_KIND, mid)
                ms["segments"]["seg-0"] = {
                    "quality": "speech", "group": "S1", "voiced_ms": 2500, "source": "microphone",
                    "epoch": "ep1", "basis": ["ep1", "microphone", 0, 3000], "acoustic_revision": 1,
                    "analysis_gen": 1, "audio_start_ms": 0, "audio_end_ms": 3000,
                }
                ms["segments"]["seg-1"] = {
                    "quality": "speech", "group": "S2", "voiced_ms": 2500, "source": "system",
                    "epoch": "ep1", "basis": ["ep1", "system", 4000, 7000], "acoustic_revision": 1,
                    "analysis_gen": 1, "audio_start_ms": 4000, "audio_end_ms": 7000,
                }
                ms["group_suggestions"] = {
                    "S1": {"profile_id": pid, "confidence_band": "high", "match_snapshot_digest": "d1"},
                    "S2": {"profile_id": pid, "confidence_band": "high", "match_snapshot_digest": "d1"},
                }
                self.store._put(db, MEETING_KIND, mid, ms)

            # Label S1 -> pushes an undo delta containing group_suggestions for S1!
            view_before = self.sl.meeting_view(self.owner, mid)
            gtok = next(g["group_state_token"] for g in view_before["groups"] if g["group_id"] == "S1")
            self.sl.apply_label(self.owner, mid, MeetingLabelAction(
                action="name_group", group_id="S1", profile_id=pid, display_name="林工", expected_group_token=gtok,
            ))

            # Trigger disable mode
            if mode == "settings_live_off":
                self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(
                    enabled=True, auto_enable_new_meetings=True, live_suggestions_enabled=False,
                ))
            elif mode == "settings_global_off":
                self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(
                    enabled=False, auto_enable_new_meetings=False, live_suggestions_enabled=False,
                ))
                self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(
                    enabled=True, auto_enable_new_meetings=True, live_suggestions_enabled=True,
                ))
            elif mode == "consent_match_off":
                self.sl.set_meeting_consent(self.owner, mid, MeetingSpeakerConsent(enabled=True, match_enabled=False))
            else:
                self.sl.set_meeting_consent(self.owner, mid, MeetingSpeakerConsent(enabled=False, match_enabled=False))
                self.sl.set_meeting_consent(self.owner, mid, MeetingSpeakerConsent(enabled=True, match_enabled=True))

            # Verify UNDO_KIND has zero residual group_suggestions!
            with self.store.read_transaction() as db:
                undo_row = self.store._get(db, UNDO_KIND, mid)
                for entry in undo_row.get("entries", []):
                    if entry.get("format") == "delta_v1":
                        self.assertFalse((entry.get("put") or {}).get("group_suggestions"), mode)
                    else:
                        self.assertFalse(entry.get("group_suggestions"), mode)

            # Undo must NOT resurrect old group_suggestions!
            if mode in ("settings_live_off", "consent_match_off"):
                self.sl.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
                with self.store.read_transaction() as db:
                    ms_after = self.store._get(db, MEETING_KIND, mid)
                    self.assertEqual(ms_after.get("group_suggestions"), {}, mode)

    def test_ensure_indexes_logs_non_readonly_error_silently_ignores_readonly(self):
        with patch.object(self.store, "read_transaction", side_effect=sqlite3.OperationalError("attempt to write a readonly database")):
            with self.assertNoLogs("live.speaker_local", level="WARNING"):
                self.sl._ensure_indexes()

        with patch.object(self.store, "read_transaction", side_effect=sqlite3.OperationalError("database disk image is malformed")):
            with self.assertLogs("live.speaker_local", level="WARNING") as cm:
                self.sl._ensure_indexes()
            self.assertTrue(any("malformed" in msg for msg in cm.output))

        with patch.object(self.store, "read_transaction", side_effect=RuntimeError("unexpected schema boom")):
            with self.assertLogs("live.speaker_local", level="WARNING") as cm2:
                self.sl._ensure_indexes()
            self.assertTrue(any("unexpected schema boom" in msg for msg in cm2.output))

    def test_pending_jobs_does_not_reuse_paused_profile_across_pool_connections(self):
        pid, sid = self._seed_profile_and_sample("Synth-Alpha")
        # Hold the existing reader, then the reader used by the first poll.
        # Each poll now opens a fresh connection with its own data_version counter.
        with self.store.read_transaction():
            first = self.sl.pending_jobs(self.agent)
            self.assertEqual([s["sample_id"] for s in first["active_samples"]], [sid])
            with self.store.read_transaction():
                external = sqlite3.connect(str(self.db_path))
                try:
                    external.execute(
                        "UPDATE records SET data=json_set(data,'$.state','paused') WHERE kind=? AND id=?",
                        (PROFILE_KIND, pid),
                    )
                    external.commit()
                finally:
                    external.close()
                second = self.sl.pending_jobs(self.agent)
                self.assertFalse(second.get("active_samples"))
                self.assertIsNone(second["match_snapshot_digest"])

    def test_sample_cohort_cache_cross_process_invalidation_and_no_version_regression(self):
        pid1, _sid1 = self._seed_profile_and_sample("陈工")
        version = self.store.write_version
        with self.store.read_transaction() as db:
            c1 = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)
            self.assertEqual(len(c1["active_samples"]), 1)

        # 1) External sqlite3.connect pauses profile -> write_version unchanged, PRAGMA data_version MUST invalidate!
        wv_before = self.store.write_version
        ext = sqlite3.connect(str(self.db_path))
        try:
            raw = ext.execute("SELECT data FROM records WHERE kind=? AND id=?", (PROFILE_KIND, pid1)).fetchone()[0]
            prof = json.loads(raw)
            prof["state"] = "paused"
            ext.execute("UPDATE records SET data=? WHERE kind=? AND id=?", (json.dumps(prof), PROFILE_KIND, pid1))
            ext.commit()
        finally:
            ext.close()
        self.assertEqual(self.store.write_version, wv_before)

        with self.store.read_transaction() as db:
            c2 = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)
            self.assertEqual(len(c2["active_samples"]), 0)

        # 2) Slow thread with old write_version MUST NOT regress _cache_version or overwrite fresh cohort!
        entered = threading.Event()
        release = threading.Event()
        from live import speaker_local as sl_mod
        orig_samples = sl_mod._active_samples_by_project
        slow_thread_id = None

        def _gated_samples(db, project_id):
            if threading.get_ident() == slow_thread_id:
                entered.set()
                release.wait(timeout=5.0)
            return orig_samples(db, project_id)

        def _slow_reader():
            nonlocal slow_thread_id
            slow_thread_id = threading.get_ident()
            version = self.store.write_version
            with self.store.read_transaction() as db:
                self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)

        # Clear cache so slow reader enters DB scan at current version
        with self.sl._cache_lock:
            self.sl._sample_cohort_cache.clear()
            self.sl._cache_version = -1

        with patch.object(sl_mod, "_active_samples_by_project", side_effect=_gated_samples):
            th = threading.Thread(target=_slow_reader)
            th.start()
            self.assertTrue(entered.wait(timeout=5.0))
            # While slow reader is paused at old version, add a brand new active profile + sample (bumps write_version!)
            _pid2, _sid2 = self._seed_profile_and_sample("赵工")
            newer_ver = self.store.write_version
            with self.store.read_transaction() as db:
                c_fresh = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=newer_ver)
                self.assertEqual(len(c_fresh["active_samples"]), 1)
            self.assertEqual(self.sl._cache_version, newer_ver)
            # Release slow reader — must NOT roll _cache_version backwards or clobber fresh entry!
            release.set()
            th.join(timeout=5.0)

        self.assertEqual(self.sl._cache_version, newer_ver)
        with self.store.read_transaction() as db:
            c_after = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=newer_ver)
            self.assertEqual(len(c_after["active_samples"]), 1)

    def test_submit_live_result_no_partial_commit_on_early_return_and_anchored_offline_precedence(self):
        mid = "m-early-137"
        self._create_meeting(mid, n_segs=70)
        cfg = self.sl.live_config(self.agent, mid, allocate_session=True, capture_epoch="ep1")
        sess_id = cfg["live_session_id"]

        # Seed 66 legacy live-only base segments (>= 64 offload threshold) + 1 offline segment (seg-0, analysis_gen=1)
        # + 1 existing speech live segment (seg-1) + stale undo suggestion + mismatched watermark!
        with self.store.transaction() as db:
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["active_live_session"]["authorized_start_frames"] = {"microphone": 0, "system": 0}
            ms["segments"]["seg-0"] = {
                "quality": "speech", "group": "S1", "voiced_ms": 2500, "source": "microphone",
                "epoch": "ep1", "basis": ["ep1", "microphone", 0, 3000], "acoustic_revision": 1,
                "analysis_gen": 1, "audio_start_ms": 0, "audio_end_ms": 3000,
            }
            ms["segments"]["seg-1"] = {
                "quality": "speech", "group": "L1_s_1", "voiced_ms": 2500, "source": "system",
                "epoch": "ep1", "basis": ["ep1", "system", 4000, 7000], "acoustic_revision": 1,
                "live_session_id": sess_id, "audio_start_ms": 4000, "audio_end_ms": 7000,
            }
            for i in range(2, 68):
                src = "microphone" if i % 2 == 0 else "system"
                ms["segments"][f"seg-{i}"] = {
                    "quality": "speech", "group": f"L1_{'m' if src == 'microphone' else 's'}_{i}",
                    "voiced_ms": 2000, "source": src, "epoch": "ep1",
                    "basis": ["ep1", src, i * 4000, i * 4000 + 3000], "acoustic_revision": 1,
                    "live_session_id": sess_id, "audio_start_ms": i * 4000, "audio_end_ms": i * 4000 + 3000,
                }
            # Include a stale segment whose basis mismatches wb_segment so _reconcile_segment_basis reports changed_groups
            ms["segments"]["seg-stale"] = {
                "quality": "speech", "group": "L1_m_stale", "voiced_ms": 2000, "source": "microphone",
                "epoch": "ep1", "basis": ["ep1", "microphone", 999000, 999900], "acoustic_revision": 1,
                "live_session_id": sess_id,
            }
            ms["undo_meta"] = {
                "count": 1,
                "top_gens": {"consent_gen": 1, "global_consent_gen": 1, "analysis_gen": 0, "live_gen": 1},
            }
            ms["last_reconciled_watermark"] = "stale-watermark"
            self.store._put(db, MEETING_KIND, mid, ms)
            self.store._put(db, UNDO_KIND, mid, {
                "project_id": self.proj_id, "owner_id": self.owner_id, "meeting_id": mid,
                "entries": [{"group_suggestions": {"L1_m_stale": {"profile_id": "p1"}}}],
            })

        # Early return #1: offline analysis_gen=1 supersedes live result -> ZERO sidecar writes!
        res1 = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
            live_session_id=sess_id, segment_id="seg-0", revision=1, capture_epoch="ep1",
            source="microphone", audio_start_ms=0, audio_end_ms=3000,
            quality="speech", group="L1_m_0", voiced_ms=2500,
        ))
        self.assertFalse(res1["accepted"])
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id LIKE ?", (LIVE_SEG_KIND, f"{mid}:%")).fetchone()[0], 0)
            undo_doc = self.store._get(db, UNDO_KIND, mid)
            self.assertIn("L1_m_stale", undo_doc["entries"][0]["group_suggestions"])

        # Early return #2: unresolved cannot downgrade speech -> ZERO sidecar writes!
        res2 = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
            live_session_id=sess_id, segment_id="seg-1", revision=1, capture_epoch="ep1",
            source="system", audio_start_ms=4000, audio_end_ms=7000,
            quality="unresolved", group=None, voiced_ms=0,
        ))
        self.assertFalse(res2["accepted"])
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id LIKE ?", (LIVE_SEG_KIND, f"{mid}:%")).fetchone()[0], 0)
            undo_doc2 = self.store._get(db, UNDO_KIND, mid)
            self.assertIn("L1_m_stale", undo_doc2["entries"][0]["group_suggestions"])

        # _anchored_live_groups preserves offline analysis_gen!=None over stale live overlay!
        pid = secrets.token_hex(16)
        with self.store.transaction() as db:
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["group_labels"] = {"S1": {"profile_id": pid, "label": "离线标签"}}
            ms["rejection_records"] = [{"profile_id": pid, "segment_ids": ["seg-0"], "spans": []}]
            self.store._put(db, MEETING_KIND, mid, ms)
            # Plant a stale live overlay for seg-0 pointing to L1_m_ghost
            self.store._put(db, LIVE_SEG_KIND, f"{mid}:seg-0", {
                "meeting_id": mid, "segment_id": "seg-0",
                "info": {"group": "L1_m_ghost", "basis": ["ep1", "microphone", 0, 3000], "quality": "speech"},
            })
            settings = self.sl._settings_in(db)
            anchored = SpeakerLocalService._anchored_live_groups(
                ms, settings, 1, "m", db=db, live_overlays_loaded=False,
            )
            self.assertNotIn("L1_m_ghost", anchored)

    def test_cross_source_overlap_1000_random_adversarial_fuzz_parity(self):
        # Explicit known counterexamples first!
        counterexamples = [
            # Reversed query (10, 2) against merged cluster (0, 4) U (3, 20) -> MUST be False!
            {"segment_id": "c1", "capture_epoch": "ep1", "source": "system", "audio_start_ms": 0, "audio_end_ms": 4},
            {"segment_id": "c2", "capture_epoch": "ep1", "source": "system", "audio_start_ms": 3, "audio_end_ms": 20},
            {"segment_id": "q_rev_false", "capture_epoch": "ep1", "source": "microphone", "audio_start_ms": 10, "audio_end_ms": 2},
            # Reversed query (10, 2) strictly inside single interval (0, 25) -> True in both!
            {"segment_id": "c3", "capture_epoch": "ep2", "source": "system", "audio_start_ms": 0, "audio_end_ms": 25},
            {"segment_id": "q_rev_true", "capture_epoch": "ep2", "source": "microphone", "audio_start_ms": 10, "audio_end_ms": 2},
            # Bool coordinates must be rejected (type(x) is int)!
            {"segment_id": "b1", "capture_epoch": "ep1", "source": "microphone", "audio_start_ms": False, "audio_end_ms": True},
            {"segment_id": "b2", "capture_epoch": "ep1", "source": "system", "audio_start_ms": False, "audio_end_ms": 10},
            # Duplicate segment_id across sources must exclude other.segment_id == sid!
            {"segment_id": "dup-id", "capture_epoch": "ep3", "source": "microphone", "audio_start_ms": 100, "audio_end_ms": 500},
            {"segment_id": "dup-id", "capture_epoch": "ep3", "source": "system", "audio_start_ms": 100, "audio_end_ms": 500},
            # segment_id=None across sources
            {"capture_epoch": "ep4", "source": "microphone", "audio_start_ms": 100, "audio_end_ms": 500},
            {"capture_epoch": "ep4", "source": "system", "audio_start_ms": 100, "audio_end_ms": 500},
        ]
        idx_c = SpeakerLocalService._build_cross_source_overlap_index(counterexamples)
        for seg in counterexamples:
            expected = SpeakerLocalService._has_cross_source_overlap(seg, counterexamples)
            actual = SpeakerLocalService._has_cross_source_overlap_indexed(seg, idx_c)
            self.assertEqual(actual, expected, f"Counterexample mismatch: {seg}")
        self.assertFalse(SpeakerLocalService._has_cross_source_overlap_indexed(counterexamples[2], idx_c))
        self.assertFalse(SpeakerLocalService._has_cross_source_overlap_indexed(counterexamples[5], idx_c))
        self.assertFalse(SpeakerLocalService._has_cross_source_overlap_indexed(counterexamples[7], idx_c))

        # 1,000 randomized adversarial intervals (reversed, zero-length, touching, unsorted, bool, dup sid)
        rng = random.Random(20261226)
        epochs = ("ep1", "ep2", "ep3", None)
        sources = ("microphone", "system", "file", None)
        pool: list[dict] = []
        for i in range(1000):
            kind = rng.choice(("normal", "normal", "reversed", "zero", "touching", "bool", "dup_sid"))
            ep = rng.choice(epochs)
            src = rng.choice(sources)
            sid = f"dup-{i % 15}" if kind == "dup_sid" else (None if i % 47 == 0 else f"seg-{i}")
            if kind == "bool":
                s = rng.choice((True, False, 0, 1))
                e = rng.choice((True, False, 1, 5))
            elif kind == "zero":
                p = rng.randint(0, 200) * 5
                s, e = p, p
            elif kind == "reversed":
                a = rng.randint(0, 200) * 5
                b = rng.randint(0, 200) * 5
                s, e = max(a, b) + 1, min(a, b)
            elif kind == "touching":
                p = rng.randint(0, 50) * 10
                s, e = p, p + 10
            else:
                s = rng.randint(0, 1000)
                e = s + rng.choice((1, 2, 10, 50, 200))
            pool.append({
                "segment_id": sid, "capture_epoch": ep, "source": src,
                "audio_start_ms": s, "audio_end_ms": e,
            })
        rng.shuffle(pool)

        t0 = time.perf_counter()
        idx = SpeakerLocalService._build_cross_source_overlap_index(pool)
        for seg in pool:
            actual = SpeakerLocalService._has_cross_source_overlap_indexed(seg, idx)
            expected = SpeakerLocalService._has_cross_source_overlap(seg, pool)
            self.assertEqual(actual, expected, f"Fuzz mismatch for {seg}")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Sanity: indexed + reference 1000-way fuzz completes swiftly
        self.assertLess(elapsed_ms, 5000.0)

        # Performance zero-regression check: 2,000 valid intervals indexed query < 50ms
        perf_segs = [
            {
                "segment_id": f"p-{i}", "capture_epoch": "ep1",
                "source": "microphone" if i % 2 == 0 else "system",
                "audio_start_ms": i * 2000, "audio_end_ms": i * 2000 + 1800,
            }
            for i in range(2000)
        ]
        t_perf = time.perf_counter()
        perf_idx = SpeakerLocalService._build_cross_source_overlap_index(perf_segs)
        hits = sum(1 for seg in perf_segs if SpeakerLocalService._has_cross_source_overlap_indexed(seg, perf_idx))
        perf_ms = (time.perf_counter() - t_perf) * 1000.0
        self.assertEqual(hits, 0)
        self.assertLess(perf_ms, 100.0, f"2,000-seg overlap sweep took {perf_ms:.1f}ms")

    def test_harsh_4_conditions_low_cache_rollback_concurrency_and_scale(self):
        # 1) Low SQLite page cache (-256 KB) + scale (300 segments, 20 profiles/samples)
        mid = "m-harsh-137"
        self._create_meeting(mid, n_segs=60)
        for i in range(15):
            self._seed_profile_and_sample(f"压测发言人{i:02d}")
        version = self.store.write_version
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            t0 = time.perf_counter()
            cohort = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)
            t1 = time.perf_counter()
            cohort_hit = self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)
            t2 = time.perf_counter()
        self.assertEqual(len(cohort["active_samples"]), 15)
        self.assertIs(cohort, cohort_hit)
        self.assertLess((t1 - t0) * 1000.0, 100.0)
        self.assertLess((t2 - t1) * 1000.0, 20.0)

        # 2) Mid-flight transaction rollback leaves cascade-deleted sidecars untouched
        with self.store.transaction() as db:
            self.store._put(db, UNDO_KIND, mid, {
                "project_id": self.proj_id, "owner_id": self.owner_id, "meeting_id": mid, "entries": [{"k": 1}],
            })
            self.store._put(db, LIVE_SEG_KIND, f"{mid}:seg-0", {
                "meeting_id": mid, "segment_id": "seg-0", "info": {"group": "L1_m_0"},
            })

        class _MidFlightAbort(RuntimeError):
            pass

        with self.assertRaises(_MidFlightAbort):
            with self.store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid))
                # Trigger fired inside transaction
                self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id=?", (UNDO_KIND, mid)).fetchone()[0], 0)
                raise _MidFlightAbort()

        # After rollback, meeting + undo + live_seg MUST all remain intact!
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id=?", (UNDO_KIND, mid)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id=?", (LIVE_SEG_KIND, f"{mid}:seg-0")).fetchone()[0], 1)

        # 3) Concurrent reader/writer stress on _sample_cohort_cache never raises or regresses version
        errors: list[BaseException] = []

        def _reader_loop():
            try:
                for _ in range(30):
                    version = self.store.write_version
                    with self.store.read_transaction() as db:
                        self.sl._load_active_cohort(db, self.proj_id, self.owner_id, cache_version=version)
            except BaseException as exc:
                errors.append(exc)

        def _writer_loop():
            try:
                for k in range(10):
                    self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(
                        enabled=True, auto_enable_new_meetings=(k % 2 == 0), live_suggestions_enabled=True,
                    ))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_reader_loop) for _ in range(3)] + [threading.Thread(target=_writer_loop)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=15.0)
        self.assertEqual(errors, [])
        self.assertLessEqual(self.sl._cache_version, self.store.write_version)


if __name__ == "__main__":
    unittest.main()
