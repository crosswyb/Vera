"""50WH regression, N-1 -> N upgrade, and harsh-condition tests for BusinessMemory & Speech Hotwords."""

import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live.business_memory import (
    BusinessMemory,
    LearnedMemory,
    _LEARNING_REVISION,
)
from live.memory_preferences import MemoryPreferences
from live.store import LiveStore
from live.transcript_refiner import collect_speech_hotwords


RECIPIENT = "model-synth-50wh"


def _tok(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _canon(value):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _when(day):
    return datetime.fromisoformat(day + "T10:00:00").timestamp()


def _count_sql(db, fn):
    count = [0]
    db.set_trace_callback(lambda _sql: count.__setitem__(0, count[0] + 1))
    try:
        res = fn()
    finally:
        db.set_trace_callback(None)
    return res, count[0]


class BusinessMemory50WHTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "bm50wh.sqlite3"
        self.store = LiveStore(self.db_path)
        self.addCleanup(self.store.close)
        self.project = self.store.seed(title="合成验证项目", fixture=True)["project_id"]
        self.owner = self.store.authenticate("fixture-owner-0")
        self.agent = self.store.authenticate("fixture-agent-3")
        self.prefs = MemoryPreferences(self.store)
        self.custom_hotwords = ("SynthBaseHW",)
        self.wb = SimpleNamespace(
            store=self.store,
            capabilities={"model_enabled": True},
            memory_preferences=self.prefs,
            _summary_revisions=lambda _db, _mid: [],
            summary_revision_source=lambda _db, _m, _a, _r: None,
            meeting_model_allowed=lambda _db, _m: True,
            provider_settings=SimpleNamespace(
                current=SimpleNamespace(
                    speech=SimpleNamespace(custom_hotwords=self.custom_hotwords),
                )
            ),
        )
        self.memory = BusinessMemory(self.wb)
        self.wb.business_memory = self.memory
        self.memory.configure(self.owner, RECIPIENT, True, realtime=True, history=True, artifact_contract=1)

    def _add_meeting(self, mid, day, *segments, state="ended", title=None, data_scope="real"):
        meeting = {
            "id": mid,
            "project_id": self.project,
            "title": title or mid,
            "state": state,
            "data_scope": data_scope,
            "created_at": _when(day),
            "ended_at": _when(day) + 300 if state == "ended" else None,
            "permissions": {"model": True, "model_recipient": RECIPIENT, "updated_at": 1},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            for idx, text in enumerate(segments, 1):
                sid = f"seg-{idx}"
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "segment_id": sid,
                    "meeting_id": mid,
                    "revision": 1,
                    "event_seq": idx,
                    "type": "transcript.final",
                    "text": text,
                    "occurred_at": str(idx),
                })
        return meeting

    def _learn(self, mid, *entries):
        self.memory.backfill(self.owner, RECIPIENT, [mid])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.assertIsNotNone(work)
        self.assertEqual(work["meeting_id"], mid)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=entries))

    def _make_learned(self, subject, key, text, *, kind="rule", aliases=(), scope="", change="new", source_id=1):
        return LearnedMemory.model_validate({
            "kind": kind,
            "subject": subject,
            "key": key,
            "text": text,
            "aliases": list(aliases),
            "scope": scope,
            "confidence": "explicit",
            "change": change,
            "sources": [{"id": source_id, "quote": text}],
        })

    # ------------------------------------------------------------------
    # 1. N-1 -> N Dirty-State Upgrade + N -> N-1 -> N Downgrade Healing
    # ------------------------------------------------------------------
    def test_n_minus_1_to_n_upgrade_backfill_and_downgrade_self_heal(self):
        legacy_path = Path(self._tmp.name) / "legacy_n1.sqlite3"
        legacy_store = LiveStore(legacy_path)
        self.addCleanup(legacy_store.close)
        proj = legacy_store.seed(title="旧版升级验证项目", fixture=True)["project_id"]
        owner = legacy_store.authenticate("fixture-owner-0")
        agent = legacy_store.authenticate("fixture-agent-3")

        # Populate N-1 schema directly WITHOUT wb_business_memory_seg_ref / new indexes / triggers
        with legacy_store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS wb_business_memory_terms (
                project TEXT NOT NULL, prefix TEXT NOT NULL, entry_id TEXT NOT NULL,
                PRIMARY KEY (project,prefix,entry_id))""")
            legacy_store._put(db, "wb_business_memory_settings", proj, {
                "enabled": True, "recipient_id": RECIPIENT, "epoch": "ep-n1",
                "enabled_since": 1, "realtime": True, "history": True,
                "memory_revision": "mr-1", "learning_paused": False,
                "artifact_contract": 1, "artifact_grant": "ag-n1",
            })
            text1 = "星河网关（XH）上线校验按双节点通过为准"
            text2 = "星河网关辅助上下文说明"
            m1 = {
                "id": "m-old-1", "project_id": proj, "title": "旧版会议一", "state": "ended",
                "data_scope": "real", "created_at": _when("2026-08-01"), "ended_at": _when("2026-08-01") + 100,
                "permissions": {"model": True, "model_recipient": RECIPIENT, "updated_at": 1},
            }
            m2 = {
                "id": "m-old-2", "project_id": proj, "title": "旧版会议二", "state": "ended",
                "data_scope": "real", "created_at": _when("2026-08-02"), "ended_at": _when("2026-08-02") + 100,
                "permissions": {"model": True, "model_recipient": RECIPIENT, "updated_at": 1},
            }
            legacy_store._put(db, "wb_meeting", "m-old-1", m1)
            legacy_store._put(db, "wb_meeting", "m-old-2", m2)
            legacy_store._put(db, "wb_segment", "m-old-1:seg-1", {
                "segment_id": "seg-1", "meeting_id": "m-old-1", "revision": 1, "event_seq": 1,
                "type": "transcript.final", "text": text1, "occurred_at": "1",
            })
            legacy_store._put(db, "wb_segment", "m-old-1:seg-2", {
                "segment_id": "seg-2", "meeting_id": "m-old-1", "revision": 1, "event_seq": 2,
                "type": "transcript.final", "text": text2, "occurred_at": "2",
            })
            legacy_store._put(db, "wb_business_memory_source", f"{proj}:m-old-1", {
                "recipient_id": RECIPIENT, "excluded": False, "automatic": False,
                "permission": 1, "grant_id": "g-old-1",
            })
            legacy_store._put(db, "wb_memory_artifact_source", f"{proj}:m-old-1:g-old-1", {
                "recipient_id": RECIPIENT, "grant_id": "g-old-1", "permission": 1, "automatic": False,
            })
            legacy_store._put(db, "wb_business_memory_job", f"{proj}:m-old-1", {
                "meeting_id": "m-old-1", "project_id": proj, "recipient_id": RECIPIENT,
                "epoch": "ep-n1", "grant_id": "g-old-1", "learning_revision": _LEARNING_REVISION,
                "status": "done", "processed": 2, "total": 2, "cursor": 2, "after": 0,
            })
            legacy_store._put(db, "wb_business_memory_job", f"{proj}:m-old-2", {
                "meeting_id": "m-old-2", "project_id": proj, "recipient_id": RECIPIENT,
                "epoch": "ep-n1", "grant_id": "g-old-2", "learning_revision": _LEARNING_REVISION,
                "status": "running", "processed": 0, "total": 1, "cursor": 0, "dispatched": True, "lease": "old",
            })
            learned_entry = {
                "id": "e-n1-learned", "version": 1, "kind": "rule", "subject": "星河网关",
                "key": "上线校验", "scope": "", "text": text1, "aliases": ["XH"],
                "effective_on": "2026-08-01", "created_at": 100.0, "updated_at": 100.0,
                "status": "active", "origin": "learned", "pinned": False,
                "meeting_id": None, "superseded_on": None, "superseded_by": None,
                "family_digest": _tok(":".join(("rule", _canon("星河网关"), _canon("上线校验")))),
                "scope_digest": _tok(""),
                "groups": [{
                    "meeting_id": "m-old-1", "explicit": True, "meeting_date": "2026-08-01",
                    "meeting_at": _when("2026-08-01") + 100, "aliases": ["XH"],
                    "effective_on": "2026-08-01", "dated_change": False, "grant_id": "g-old-1",
                    "grounded": True, "learning_revision": _LEARNING_REVISION,
                    "dependencies": {"seg-2": 1},
                    "quotes": [{
                        "meeting_id": "m-old-1", "segment_id": "seg-1", "revision": 1, "event_seq": 1,
                        "offset": 0, "length": len(text1), "digest": _tok(text1),
                        "quote_key": _tok(_canon(text1)), "segment_key": _tok(_canon(text1)),
                    }],
                }],
            }
            manual_scoped = {
                "id": "e-n1-scoped", "version": 1, "kind": "rule", "subject": "仅本场规则",
                "key": "备注", "scope": "", "text": "仅限旧版会议二生效", "aliases": [],
                "effective_on": "2026-08-02", "created_at": 101.0, "updated_at": 101.0,
                "status": "active", "origin": "manual", "pinned": False, "groups": [],
                "meeting_id": "m-old-2", "superseded_on": None, "superseded_by": None,
                "family_digest": _tok(":".join(("rule", _canon("仅本场规则"), _canon("备注")))),
                "scope_digest": _tok(""),
            }
            legacy_store._put(db, "wb_business_memory_entry", f"{proj}:e-n1-learned", learned_entry)
            legacy_store._put(db, "wb_business_memory_entry", f"{proj}:e-n1-scoped", manual_scoped)
            db.execute("INSERT INTO wb_business_memory_terms VALUES (?,?,?)", (proj, _canon("星河网关")[:2], "e-n1-learned"))

        # Open with Version N BusinessMemory -> must backfill seg_ref and build all indexes cleanly
        wb_n = SimpleNamespace(
            store=legacy_store,
            capabilities={"model_enabled": True},
            _summary_revisions=lambda _db, _mid: [],
            summary_revision_source=lambda _db, _m, _a, _r: None,
            meeting_model_allowed=lambda _db, _m: True,
        )
        bm_n = BusinessMemory(wb_n)
        wb_n.business_memory = bm_n

        with legacy_store.read_transaction() as db:
            # Verify schema marker & backfilled seg_ref rows
            self.assertIsNotNone(bm_n._read(db, "wb_schema", "business_memory_seg_ref_v1"))
            seg_refs = {tuple(r) for r in db.execute(
                "SELECT meeting_id, segment_id, entry_id FROM wb_business_memory_seg_ref WHERE project=?",
                (proj,),
            ).fetchall()}
            self.assertIn(("m-old-1", "seg-1", "e-n1-learned"), seg_refs)
            self.assertIn(("m-old-1", "seg-2", "e-n1-learned"), seg_refs)
            self.assertIn(("m-old-2", "\x00meeting", "e-n1-scoped"), seg_refs)

            # Verify EXPLAIN QUERY PLAN uses every new index
            plan_terms = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM wb_business_memory_terms WHERE project=? AND entry_id=?",
                (proj, "e-n1-learned"),
            ))
            self.assertIn("idx_bm_terms_entry", plan_terms)
            plan_fam = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT id, data FROM records WHERE kind='wb_business_memory_entry' "
                "AND json_extract(data,'$.family_digest')=? AND json_extract(data,'$.scope_digest')=?",
                (learned_entry["family_digest"], learned_entry["scope_digest"]),
            ))
            self.assertIn("idx_bm_entry_family", plan_fam)
            plan_rec = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT id, data FROM records WHERE kind='wb_business_memory_job' "
                "AND json_extract(data,'$.status')='running'"
            ))
            self.assertIn("idx_records_bm_job_status", plan_rec)

            # Verify artifact_selection & settings read legacy entries seamlessly
            sel = bm_n.artifact_selection(db, proj, RECIPIENT, "星河网关上线校验怎么执行？")
            self.assertIsNotNone(sel)
            self.assertEqual([c["id"] for c in sel["cards"]], ["e-n1-learned"])

        view = bm_n.settings(owner, RECIPIENT)
        self.assertEqual({e["id"]: e["status"] for e in view["entries"]}, {
            "e-n1-learned": "ready",
            "e-n1-scoped": "ready",
        })

        # Verify recover() fixes only the running job
        with legacy_store.transaction() as db:
            bm_n.recover(db)
            j2 = bm_n._read(db, "wb_business_memory_job", f"{proj}:m-old-2")
            self.assertEqual(j2["status"], "failed")
            self.assertEqual(j2["error"], "interrupted")

        # Verify forget_meeting() removes meeting-scoped manual entry with empty groups!
        with legacy_store.transaction() as db:
            bm_n.forget_meeting(db, "m-old-2", proj)
            self.assertIsNone(bm_n._read(db, "wb_business_memory_entry", f"{proj}:e-n1-scoped"))
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref WHERE project=? AND meeting_id=?",
                           (proj, "m-old-2")).fetchone()[0],
                0,
            )

        # Simulate N -> N-1 -> N downgrade write: directly insert a brand new entry via raw SQL
        with legacy_store.transaction() as db:
            raw_entry = {**learned_entry, "id": "e-downgrade-raw"}
            legacy_store._put(db, "wb_business_memory_entry", f"{proj}:e-downgrade-raw", raw_entry)
            dirty_ids = {r[0] for r in db.execute("SELECT record_id FROM wb_business_memory_seg_ref_dirty")}
            self.assertIn(f"{proj}:e-downgrade-raw", dirty_ids)
            # Invalidate seg-2 (a dependency!) -> must self-heal dirty seg_ref and strip BOTH entries!
            m1_fresh = legacy_store._get(db, "wb_meeting", "m-old-1")
            bm_n.invalidate_segments(db, m1_fresh, {"seg-2": 1})
            self.assertEqual(bm_n._read(db, "wb_business_memory_entry", f"{proj}:e-n1-learned")["status"], "unavailable")
            self.assertEqual(bm_n._read(db, "wb_business_memory_entry", f"{proj}:e-downgrade-raw")["status"], "unavailable")
            m1_job = bm_n._read(db, "wb_business_memory_job", f"{proj}:m-old-1")
            self.assertIn("seg-1", m1_job.get("recheck", {}))

    # ------------------------------------------------------------------
    # 2. _view_cache Mutation Isolation + 4-Entry Cap
    # ------------------------------------------------------------------
    def test_view_cache_mutation_isolation_and_cap(self):
        self._add_meeting("m-vc", "2026-08-01", "北极星平台接入默认走内网通道")
        self._learn("m-vc", self._make_learned("北极星平台", "接入方式", "北极星平台接入默认走内网通道"))

        v1 = self.memory.settings(self.owner, RECIPIENT)
        self.assertEqual(len(v1["entries"]), 1)
        # Mutate returned payload aggressively — must NOT corrupt cached JSON!
        v1["enabled"] = False
        v1["entries"][0]["text"] = "MUTATED"
        v1["entries"].clear()
        v1["sources"].clear()

        v2 = self.memory.settings(self.owner, RECIPIENT)
        self.assertTrue(v2["enabled"])
        self.assertEqual(len(v2["entries"]), 1)
        self.assertEqual(v2["entries"][0]["text"], "北极星平台接入默认走内网通道")
        self.assertEqual(len(v2["sources"]), 1)

        # Cache must stay bounded at <= 4 entries across distinct recipients
        for idx in range(6):
            self.memory.settings(self.owner, f"recipient-{idx}")
        with self.memory._view_cache_lock:
            self.assertLessEqual(len(self.memory._view_cache), 4)

    # ------------------------------------------------------------------
    # 3. artifact_selection Exact Sibling Conflict + NFKC + Substring
    # ------------------------------------------------------------------
    def test_artifact_selection_preserves_sibling_conflict_and_nfkc_recall(self):
        # Conflicting siblings where ONLY sibling 1 has alias "ALPHA9", sibling 2 has no alias
        self._add_meeting("m-c1", "2026-08-01", "华东北区项目（ALPHA9）验收按抽检10%执行")
        self._add_meeting("m-c2", "2026-08-02", "华东北区项目验收按全量100%执行")
        self._learn("m-c1", self._make_learned("华东北区项目", "验收", "华东北区项目（ALPHA9）验收按抽检10%执行", aliases=("ALPHA9",)))
        self._learn("m-c2", self._make_learned("华东北区项目", "验收", "华东北区项目验收按全量100%执行"))

        # Unique non-conflicting entry with fullwidth ASCII alias ＮＲＴ and CJK substring
        self._add_meeting("m-nfkc", "2026-08-03", "华南星云网关（ＮＲＴ）日志保留30天")
        self._learn("m-nfkc", self._make_learned("华南星云网关", "日志保留", "华南星云网关（ＮＲＴ）日志保留30天", aliases=("ＮＲＴ",)))

        with self.store.read_transaction() as db:
            # Querying by ALPHA9 hits sibling 1; sibling 2 MUST be fetched via idx_bm_entry_family and suppress conflict!
            conflict_res = self.memory.artifact_selection(db, self.project, RECIPIENT, "ALPHA9 怎么验收？")
            self.assertIsNone(conflict_res)

            # Querying by ASCII "nrt" must still match fullwidth "ＮＲＴ"
            nfkc_res = self.memory.artifact_selection(db, self.project, RECIPIENT, "nrt 日志保留多久？")
            self.assertIsNotNone(nfkc_res)
            self.assertEqual(len(nfkc_res["cards"]), 1)
            self.assertIn("30天", nfkc_res["cards"][0]["text"])

            # CJK substring ("星云网关" inside "华南星云网关") must still match
            sub_res = self.memory.artifact_selection(db, self.project, RECIPIENT, "星云网关日志保留几天？")
            self.assertIsNotNone(sub_res)
            self.assertEqual(len(sub_res["cards"]), 1)

    # ------------------------------------------------------------------
    # 4. match() Pooled Connection Cleanup Under Tight Deadline & Contention
    # ------------------------------------------------------------------
    def test_match_deadline_timeout_does_not_poison_pooled_read_connection(self):
        self._add_meeting("m-src", "2026-08-01", "天穹引擎部署要求使用双活模式")
        self._learn("m-src", self._make_learned("天穹引擎", "部署", "天穹引擎部署要求使用双活模式"))
        live = self._add_meeting("m-live", "2026-08-05", state="active")

        # Sanity: normal match succeeds
        hit = self.memory.match(self.agent, live, ["天穹引擎部署有什么要求？"], RECIPIENT)
        self.assertEqual(len(hit.get("entries", [])), 1)

        # Force immediate deadline expiration (simulates slow device / tight timeout)
        with patch("live.business_memory._MATCH_SECONDS", -1.0):
            timed_out = self.memory.match(self.agent, live, ["天穹引擎部署有什么要求？"], RECIPIENT)
            self.assertEqual(timed_out, {})

        # Immediately run another match + read_transaction on the SAME pooled read connection:
        # must succeed with zero leftover progress_handler interruption and busy_timeout restored!
        hit_after = self.memory.match(self.agent, live, ["天穹引擎部署有什么要求？"], RECIPIENT)
        self.assertEqual(len(hit_after.get("entries", [])), 1)
        with self.store.read_transaction() as db:
            timeout_ms = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout_ms, 10000)

    # ------------------------------------------------------------------
    # 5. claim() Precheck Skips Non-Due Queued & Active Running Jobs
    # ------------------------------------------------------------------
    def test_claim_read_precheck_skips_future_queued_and_active_running_jobs(self):
        self._add_meeting("m-q", "2026-08-01", "测试未来排队任务")
        self._add_meeting("m-r", "2026-08-02", "测试运行中租约任务")
        now = time.time()
        with self.store.transaction() as db:
            config = self.memory._config(db, self.project)
            for mid, status, extra in (
                ("m-q", "queued", {"after": now + 600, "deadline": 0}),
                ("m-r", "running", {"after": 0, "deadline": now + 600, "lease": "active-lease"}),
            ):
                self.store._put(db, "wb_business_memory_job", f"{self.project}:{mid}", {
                    "meeting_id": mid, "project_id": self.project, "recipient_id": RECIPIENT,
                    "epoch": config["epoch"], "grant_id": f"g-{mid}", "learning_revision": _LEARNING_REVISION,
                    "status": status, "processed": 0, "total": 1, "cursor": 0,
                    "created_at": now, "meeting_ended_at": now, **extra,
                })
        # Should return None on read-only precheck WITHOUT entering store.transaction()
        with patch.object(self.store, "transaction", side_effect=AssertionError("should not acquire write txn")):
            self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))

    # ------------------------------------------------------------------
    # 6. collect_speech_hotwords() Byte-Cap Exactness, Live Cache & Rollback Safety
    # ------------------------------------------------------------------
    def test_hotwords_across_pooled_connections_and_an_older_snapshot(self):
        active = self._add_meeting("m-pooled", "2026-08-05", state="active")
        entry = {"id": "late", "project_id": self.project, "status": "active",
                 "origin": "manual", "pinned": True, "subject": "PooledFreshTerm",
                 "key": "说明", "text": "合成数据", "aliases": [], "groups": []}
        read = lambda db: collect_speech_hotwords(self.wb, db, active)
        with self.store.read_transaction() as old:
            epoch = self.memory._hotwords_epoch(old)
            self.assertNotIn("PooledFreshTerm", read(old))
            # Another supported writer may not maintain the new epoch yet.
            ext = sqlite3.connect(str(self.db_path))
            try:
                ext.execute("DROP TRIGGER trg_bm_seg_ref_dirty_ins")
                ext.execute("INSERT INTO records VALUES ('wb_business_memory_entry', ?, ?)",
                            (self.project + ":late", json.dumps(entry)))
                ext.commit()
            finally:
                ext.close()
            with self.store.read_transaction() as current:
                self.assertIsNot(old, current)
                self.assertEqual(self.memory._hotwords_epoch(current), epoch)
                self.assertIn("PooledFreshTerm", read(current))
                self.assertNotIn("PooledFreshTerm", read(old))
                self.assertIn("PooledFreshTerm", read(current))
        with self.store.read_transaction() as reopened:
            self.assertIn("PooledFreshTerm", read(reopened))

    def test_hotwords_cache_invalidation_exact_byte_cap_and_rollback_isolation(self):
        self._add_meeting("m-hw1", "2026-08-01", "苍穹平台支持Go语言插件扩展")
        self._learn("m-hw1", self._make_learned("苍穹平台", "插件", "苍穹平台支持Go语言插件扩展"))
        active = self._add_meeting("m-hw-live", "2026-08-05", state="active", title="苍穹平台 讨论")

        # Add an unprefixed legacy/test entry + a tiny 2-byte ASCII term after big padding
        with self.store.transaction() as db:
            for idx in range(30):
                self.store._put(db, "wb_business_memory_entry", f"{self.project}:pad-{idx:02d}", {
                    "id": f"pad-{idx:02d}", "project_id": self.project, "status": "active",
                    "origin": "manual", "subject": f"超长组件术语名称编号{idx:02d}",
                    "key": "说明", "text": "占位", "aliases": [], "groups": [],
                })
            # Put a 2-byte term "Go" at the very end so byte cap exactness is exercised
            self.store._put(db, "wb_business_memory_entry", "unprefixed-go", {
                "id": "unprefixed-go", "project_id": self.project, "status": "active",
                "origin": "manual", "subject": "Go", "key": "语言", "text": "Go语言", "aliases": [],
            })

        with self.store.read_transaction() as db:
            hw_tight = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=120)
            self.assertLessEqual(len("、".join(hw_tight).encode("utf-8")), 120)
            # Even when long Chinese terms stop fitting, short 2-byte "Go" fits in remaining bytes!
            hw_full = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertIn("苍穹平台", hw_full)
            self.assertIn("Go", hw_full)

        # Live wb.audio() writes segments to active meeting -> hotwords cache MUST stay warm (1 SQL: epoch check)
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", "m-hw-live:seg-live-1", {
                "segment_id": "seg-live-1", "meeting_id": "m-hw-live", "revision": 1,
                "event_seq": 1, "type": "transcript.final", "text": "实时转写片段",
            })
        with self.store.read_transaction() as db:
            hw_warm, sql_warm = _count_sql(db, lambda: collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400))
            self.assertEqual(hw_warm, hw_full)
            self.assertLessEqual(sql_warm, 2)

        # Rolled-back write MUST NOT poison hotwords cache for subsequent readers!
        class _Abort(RuntimeError):
            pass

        with self.assertRaises(_Abort):
            with self.store.transaction() as db:
                self.store._put(db, "wb_business_memory_entry", f"{self.project}:ghost-entry", {
                    "id": "ghost-entry", "project_id": self.project, "status": "active",
                    "origin": "manual", "pinned": True, "subject": "GhostRolledBackTerm",
                    "key": "测试", "text": "应被回滚", "aliases": [], "groups": [],
                })
                inside_tx = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
                self.assertIn("GhostRolledBackTerm", inside_tx)
                raise _Abort()

        with self.store.read_transaction() as db:
            after_rollback = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertNotIn("GhostRolledBackTerm", after_rollback)

        # Updating custom_hotwords invalidates cache immediately
        self.wb.provider_settings.current.speech.custom_hotwords = ("SynthUpdatedHW",)
        with self.store.read_transaction() as db:
            after_custom = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertEqual(after_custom[0], "SynthUpdatedHW")

        # Updating memory_preferences invalidates cache immediately
        self.prefs.create(self.owner, {"kind": "term", "key": "星云", "value": "NebulaTerm"})
        with self.store.read_transaction() as db:
            after_pref = collect_speech_hotwords(self.wb, db, active, limit=40, max_bytes=400)
            self.assertIn("NebulaTerm", after_pref)

    # ------------------------------------------------------------------
    # 7. Harsh Conditions: Mid-Flight Rollback Atomicity + Low SQLite Cache + SQL Bounds
    # ------------------------------------------------------------------
    def test_harsh_conditions_rollback_atomicity_low_cache_and_sql_bounds(self):
        # Populate 200 synthetic entries across 40 meetings to assert strict SQL query ceilings
        base_ts = _when("2026-08-01")
        with self.store.transaction() as db:
            for mi in range(40):
                mid = f"m-scale-{mi:03d}"
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": self.project, "title": f"规模会议{mi}", "state": "ended",
                    "data_scope": "real", "created_at": base_ts + mi * 600, "ended_at": base_ts + mi * 600 + 300,
                    "permissions": {"model": True, "model_recipient": RECIPIENT, "updated_at": 1},
                })
                gid = f"g-scale-{mi:03d}"
                self.store._put(db, "wb_business_memory_source", f"{self.project}:{mid}", {
                    "recipient_id": RECIPIENT, "excluded": False, "automatic": False, "permission": 1, "grant_id": gid,
                })
                self.store._put(db, "wb_memory_artifact_source", f"{self.project}:{mid}:{gid}", {
                    "recipient_id": RECIPIENT, "grant_id": gid, "permission": 1, "automatic": False,
                })
                for si in range(1, 6):
                    sid = f"seg-{si}"
                    txt = f"星图组件{mi:03d}（XT{mi:03d}S{si}）的规则项{si}统一按标准流程核验。"
                    self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                        "segment_id": sid, "meeting_id": mid, "revision": 1, "event_seq": si,
                        "type": "transcript.final", "text": txt, "occurred_at": str(si),
                    })
                    entry = {
                        "id": f"e-scale-{mi:03d}-{si}", "version": 1, "kind": "rule",
                        "subject": f"星图组件{mi:03d}", "key": f"规则项{si}", "scope": "",
                        "text": txt, "aliases": [f"XT{mi:03d}S{si}"], "effective_on": "2026-08-01",
                        "created_at": base_ts + mi * 10 + si, "updated_at": base_ts + mi * 10 + si,
                        "status": "active", "origin": "learned", "pinned": False,
                        "meeting_id": None, "superseded_on": None, "superseded_by": None,
                        "groups": [{
                            "meeting_id": mid, "explicit": True, "meeting_date": "2026-08-01",
                            "meeting_at": base_ts + mi * 600 + 300, "aliases": [f"XT{mi:03d}S{si}"],
                            "effective_on": "2026-08-01", "dated_change": False, "grant_id": gid,
                            "grounded": True, "learning_revision": _LEARNING_REVISION,
                            "dependencies": {f"seg-{(si % 5) + 1}": 1},
                            "quotes": [{
                                "meeting_id": mid, "segment_id": sid, "revision": 1, "event_seq": si,
                                "offset": 0, "length": len(txt), "digest": _tok(txt),
                                "quote_key": _tok(_canon(txt)), "segment_key": _tok(_canon(txt)),
                            }],
                        }],
                    }
                    self.memory._save_entry(db, self.project, entry)

        # Constrained/old device: shrink SQLite page cache to 256 KB
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            with self.memory._view_cache_lock:
                self.memory._view_cache.clear()
            view, sql_view = _count_sql(
                db, lambda: self.memory._view(db, self.project, RECIPIENT, expected_version=self.store.write_version)
            )
            self.assertEqual(len(view["entries"]), 200)
            self.assertLessEqual(sql_view, 25)

            sel, sql_sel = _count_sql(
                db, lambda: self.memory.artifact_selection(db, self.project, RECIPIENT, "星图组件010的规则项2怎么核验？")
            )
            self.assertIsNotNone(sel)
            self.assertLessEqual(sql_sel, 25)

            rec, sql_rec = _count_sql(
                db, lambda: self.memory.ask_recall(db, self.project, RECIPIENT, None, lambda _m: True, "星图组件010规则项2")
            )
            self.assertTrue(rec["anchors"])
            self.assertLessEqual(sql_rec, 20)

        # Mid-flight disconnect / aborted transaction rollback must leave seg_ref & records 100% consistent
        class _Disconnect(RuntimeError):
            pass

        with self.store.read_transaction() as db:
            m10 = self.store._get(db, "wb_meeting", "m-scale-010")
            before_refs = db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref").fetchone()[0]
        with self.assertRaises(_Disconnect):
            with self.store.transaction() as db:
                self.memory.invalidate_segments(db, m10, {"seg-1": 1})
                raise _Disconnect()
        with self.store.read_transaction() as db:
            after_refs = db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref").fetchone()[0]
            self.assertEqual(before_refs, after_refs)
            self.assertEqual(
                self.memory._read(db, "wb_business_memory_entry", f"{self.project}:e-scale-010-1")["status"],
                "active",
            )

        # invalidate_segments miss must execute O(1) SQL queries without scanning entries
        with self.store.transaction() as db:
            _, sql_miss = _count_sql(db, lambda: self.memory.invalidate_segments(db, m10, {"seg-nonexistent": 1}))
            self.assertLessEqual(sql_miss, 20)


if __name__ == "__main__":
    unittest.main()
