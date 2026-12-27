"""50WH Round-4 regression, EXPLAIN QUERY PLAN, parity, and 4-harsh-condition tests for:
1. GET /live/v2/home (cold SQL GROUP BY pushdown + bounded LRU hot cache with role/external fencing)
2. POST /live/v2/meetings/<mid>/references/search (idx_wb_local_material_mid_created + DF>250 meta early-stop)
3. POST /internal/live/v2/speaker-local/analyze/<job_id>/{claim,heartbeat,complete} (idx_spk_analysis_job_id)
4. GET /live/v2/feishu/settings + feishu_receipts.expire (3 zero-sidecar partial expression indexes)
5. GET /live/v2/meetings/<mid>/speaker-local & POST .../named-export (per-meeting watermark LRU + single-pass export)
6. GET /live/v2/settings/business-memory (_view_cache decoupled from unrelated store.write_version bumps)

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.business_memory import FINISHED_MEMORY_ASK_DISABLE_ENV, LearnedMemory
from live.feishu_receipts import RECEIPT, expire as expire_receipts, list_receipts
from live.feishu_sync import JOB as FEISHU_JOB, FeishuSync
from live.meeting_references import MeetingReferences
from live.recording_archive import identity as file_identity
from live.speaker_local import (
    DEFAULT_MODEL_GENERATION,
    LIVE_SEG_KIND,
    MEETING_KIND,
    PROFILE_KIND,
    SAMPLE_KIND,
    SETTINGS_KIND,
    MeetingLabelAction,
    NativeAnalyzeComplete,
    NativeAnalyzeHeartbeat,
    NativeAnalyzedSegment,
    NativeVaultHealthReport,
    SpeakerLocalService,
    SpeakerLocalSettingsUpdate,
)
from live.store import LiveError, LiveStore, SCHEMA_USER_VERSION, encode
from tests.workbench_search_fixture import offline_workbench
from live.workbench_contracts import NewMeeting, Utterance


def _explain(db, sql, params=()):
    return " | ".join(str(r[3]) for r in db.execute("EXPLAIN QUERY PLAN " + sql, params))


def _seed_meeting_row(
    store,
    db,
    *,
    mid: str,
    project_id: str,
    state: str = "ended",
    title: str = "Synth Meeting",
    created_at: float = 1_700_000_000.0,
    output_root: str = "",
    recordings: list | None = None,
    base_files: dict | None = None,
    extra: dict | None = None,
):
    row = {
        "id": mid,
        "project_id": project_id,
        "title": title,
        "state": state,
        "mode": "real",
        "data_scope": "synthetic",
        "input_kind": "live",
        "folder": mid,
        "directory": mid,
        "output_root": output_root,
        "created_at": created_at,
        "updated_at": created_at,
        "ended_at": created_at + 120.0 if state == "ended" else 0,
        "generation": 1,
        "research_paused": False,
        "coordinator_state": "idle",
        "permissions": {"model": True, "search": False, "auto_search": False, "updated_at": 1},
        "capture": {"status": "stopped" if state == "ended" else "recording", "updated_at": created_at},
        "recordings": recordings or [],
        "base_files": base_files or {},
        "merged_audio": {},
        "summary": {"state": "idle"},
    }
    if extra:
        row.update(extra)
    store._put(db, "wb_meeting", mid, row)
    return row


class _DummyFeishuCLI:
    def status(self, verify=False):
        return {"available": True, "connected": False, "account_name": "", "configured": False, "message": "", "version": ""}


class Test50WHR4BackendRoutesCache(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-r4-routes-")).resolve()
        self.state_dir = self.tmp / "state"
        self.out_dir = self.tmp / "out"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._old_env = {
            k: os.environ.get(k)
            for k in ("VERA_WORKBENCH_STATE_DIR", "VERA_WORKBENCH_OUTPUT_ROOT", FINISHED_MEMORY_ASK_DISABLE_ENV)
        }
        os.environ["VERA_WORKBENCH_STATE_DIR"] = str(self.state_dir)
        os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = str(self.out_dir)
        self.clock = 1_750_000_000.0
        self.store = LiveStore(self.state_dir / "workbench.sqlite3")
        self.wb = offline_workbench(self.store, self.out_dir, capabilities={"model_enabled": True, "search_enabled": True})
        self.sl = SpeakerLocalService(self.wb, now=lambda: self.clock)
        self.wb.speaker_local = self.sl
        self.feishu = FeishuSync(self.store, _DummyFeishuCLI())
        seed = self.store.seed(title="合成路由优化项目", fixture=True)
        self.project_id = seed["project_id"]
        self.owner = self.store.authenticate(seed["members"][0]["token"])
        self.member = self.store.authenticate(seed["members"][1]["token"])
        self.agent = self.store.authenticate(seed["members"][3]["token"])

    def tearDown(self):
        self.store.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # 1. Schema invariants + EXPLAIN QUERY PLAN for all 5 new indexes
    # ------------------------------------------------------------------
    def test_zero_sidecar_zero_trigger_zero_user_version_and_all_5_index_plans(self):
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_USER_VERSION)
            self.assertEqual(SCHEMA_USER_VERSION, 2)
            idx_names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            expected_new = {
                "idx_wb_local_material_mid_created",
                "idx_spk_analysis_job_id",
                "idx_feishu_job_proj_created",
                "idx_feishu_receipt_proj_del",
                "idx_feishu_receipt_exp",
            }
            self.assertTrue(expected_new <= idx_names, expected_new - idx_names)

        # Populate realistic cardinality across single-project AND multi-project rows and ANALYZE
        now = time.time()
        with self.store.transaction() as db:
            for i in range(60):
                db.execute(
                    "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                    (f"doc-{i:03d}", "m-idx-1" if i < 15 else f"m-idx-{i}", f"f{i}.md", 10, float(i), ""),
                )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (
                        MEETING_KIND,
                        f"m-spk-{i:03d}",
                        encode({
                            "project_id": self.project_id,
                            "owner_id": self.owner["id"],
                            "meeting_id": f"m-spk-{i:03d}",
                            "schema_version": 3,
                            "enabled": True,
                            "analysis_job": {"state": "completed", "job_id": f"{i:032x}"},
                        }),
                    )
                    for i in range(120)
                ],
            )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (
                        FEISHU_JOB,
                        f"fj-{i:04d}",
                        encode({
                            "id": f"fj-{i:04d}",
                            "project_id": self.project_id,
                            "state": "sent",
                            "created_at": now - i,
                            "updated_at": now - i,
                            "title": f"Job {i}",
                        }),
                    )
                    for i in range(400)
                ],
            )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (
                        RECEIPT,
                        f"fr-{i:04d}",
                        encode({
                            "id": f"fr-{i:04d}",
                            "project_id": self.project_id,
                            "document": "received",
                            "message": "stopped",
                            "deleted_at": now - i,
                            "expires_at": now + (1000.0 if i >= 50 else -100.0),
                        }),
                    )
                    for i in range(200)
                ],
            )
            db.execute("ANALYZE")

        with self.store.read_transaction(fenced=True) as db:
            # 1) idx_wb_local_material_mid_created
            p_mat = _explain(
                db,
                "SELECT doc_id, file_name, chunk_count, created_at FROM wb_local_material "
                "WHERE meeting_id=? ORDER BY created_at, doc_id",
                ("m-idx-1",),
            )
            self.assertIn("idx_wb_local_material_mid_created", p_mat)
            self.assertNotIn("USE TEMP B-TREE", p_mat)

            # 2) idx_spk_analysis_job_id
            p_spk = _explain(
                db,
                """SELECT id, data FROM records
                   WHERE kind='wb_voice_local_meeting'
                     AND json_extract(data, '$.project_id')=?
                     AND json_extract(data, '$.analysis_job.job_id') IS NOT NULL
                     AND json_extract(data, '$.analysis_job.job_id')=?""",
                (self.project_id, f"{42:032x}"),
            )
            self.assertIn("idx_spk_analysis_job_id", p_spk)
            self.assertNotIn("SCAN records", p_spk)

            # 3) idx_feishu_job_proj_created
            p_fjob = _explain(
                db,
                """SELECT data FROM records
                   WHERE kind='wb_feishu_job'
                     AND json_extract(data,'$.project_id')=?
                   ORDER BY json_extract(data,'$.created_at') DESC LIMIT 50""",
                (self.project_id,),
            )
            self.assertIn("idx_feishu_job_proj_created", p_fjob)
            self.assertNotIn("USE TEMP B-TREE", p_fjob)

            # 4) idx_feishu_receipt_proj_del (single-project analyzed DB!)
            p_frec = _explain(
                db,
                """SELECT data FROM records
                   WHERE kind='wb_feishu_deleted_receipt'
                     AND json_extract(data,'$.project_id')=?
                     AND +json_extract(data,'$.expires_at')>?
                   ORDER BY json_extract(data,'$.deleted_at') DESC, id""",
                (self.project_id, now),
            )
            self.assertIn("idx_feishu_receipt_proj_del", p_frec)
            self.assertNotIn("USE TEMP B-TREE", p_frec)

            # 5) idx_feishu_receipt_exp (both SELECT 1 and DELETE)
            p_fexp_sel = _explain(
                db,
                """SELECT 1 FROM records INDEXED BY idx_feishu_receipt_exp
                   WHERE kind='wb_feishu_deleted_receipt'
                     AND json_extract(data,'$.expires_at') IS NOT NULL
                     AND json_extract(data,'$.expires_at')<=?
                   LIMIT 1""",
                (now,),
            )
            self.assertIn("idx_feishu_receipt_exp", p_fexp_sel)
        # Compile the DELETE (including triggers) on the writer used by expire().
        with self.store.transaction() as db:
            p_fexp_del = _explain(
                db,
                """DELETE FROM records INDEXED BY idx_feishu_receipt_exp
                   WHERE kind='wb_feishu_deleted_receipt'
                     AND json_extract(data,'$.expires_at') IS NOT NULL
                     AND json_extract(data,'$.expires_at')<=?""",
                (now,),
            )
            self.assertIn("idx_feishu_receipt_exp", p_fexp_del)

    # ------------------------------------------------------------------
    # 2. Target 1: /home cold parity + hot cache isolation & invalidation
    # ------------------------------------------------------------------
    def _legacy_home(self, principal):
        """Reference pre-optimization Workbench.home implementation for exact parity checks."""
        from live.feishu_sync import project_home_confirmation
        from live.workbench import DELETION_FENCED_STATES

        with self.store.read_transaction() as db:
            member = self.store._acl(db, principal, principal["project_id"])
            all_meetings = [m for m in self.store._all(db, "wb_meeting") if m["project_id"] == principal["project_id"]]
            deletion_status = (
                [self.wb._deletion_status(m) for m in all_meetings if m["state"] in DELETION_FENCED_STATES]
                if member["role"] == "owner"
                else []
            )
            meetings = [m for m in all_meetings if m["state"] not in DELETION_FENCED_STATES]
            mid_list = [m["id"] for m in meetings]
            questions = {}
            documents = []
            for offset in range(0, len(mid_list), 200):
                chunk = mid_list[offset:offset + 200]
                placeholders = ",".join("?" for _ in chunk)
                for q in self.wb._question_summaries(db, chunk):
                    questions[q["id"]] = q
                for did, mid, qid, qver, state, basis_stale, created_at in db.execute(
                    f"SELECT id, meeting_id, question_id, question_version, state, basis_stale, created_at "
                    f"FROM wb_document_meta WHERE meeting_id IN ({placeholders})",
                    chunk,
                ):
                    documents.append({
                        "id": did, "meeting_id": mid, "question_id": qid,
                        "question_version": qver, "state": state,
                        "basis_stale": bool(basis_stale), "created_at": created_at,
                    })
            materials = []
            for d in documents:
                q = questions.get(d["question_id"])
                if q and d["state"] != "superseded":
                    materials.append({
                        "id": d["id"], "meeting_id": d["meeting_id"], "question_id": q["id"],
                        "title": q["title"], "version": d["question_version"], "state": d["state"],
                        "basis_stale": d.get("basis_stale", False), "created_at": d["created_at"],
                    })
            qs_by_mid = {}
            for q in questions.values():
                qs_by_mid.setdefault(q["meeting_id"], []).append(q)
            ds_by_mid = {}
            for d in documents:
                ds_by_mid.setdefault(d["meeting_id"], []).append(d)
            rows = []
            for m in meetings:
                qs = qs_by_mid.get(m["id"], ())
                ds = ds_by_mid.get(m["id"], ())
                base_count = sum(f["state"] == "saved" for f in m.get("base_files", {}).values())
                audio_count = sum(r["state"] in {"saved", "partial"} for r in m.get("recordings", []))
                row = self.wb._redact_meeting_for_role(m, member["role"])
                if isinstance(row.get("summary"), dict) and ("result" in row["summary"] or "result_hash" in row["summary"]):
                    row["summary"] = {k: v for k, v in row["summary"].items() if k not in {"result", "result_hash"}}
                row["question_count"] = len(qs)
                row["document_count"] = sum(d["state"] == "saved" for d in ds) + base_count + audio_count
                row["updated_at"] = max(
                    [m["created_at"], m.get("renamed_at", 0), m.get("ended_at", 0), m.get("capture", {}).get("updated_at", 0)]
                    + [q["updated_at"] if q.get("updated_at") is not None else q["created_at"] for q in qs]
                )
                rows.append(row)
            payload = {
                "member": member,
                "project": self.store._get(db, "project", principal["project_id"]),
                "meetings": sorted(rows, key=lambda m: m["updated_at"], reverse=True),
                "materials": sorted(materials, key=lambda d: d["created_at"], reverse=True),
                "deletion_status": sorted(deletion_status, key=lambda m: m["created_at"], reverse=True),
                "capabilities": self.wb._public_capabilities(member),
                "update_readiness": self.wb._update_readiness(all_meetings, questions.values(), documents),
            }
            if member["role"] == "owner":
                payload["feishu_needs_confirmation"] = project_home_confirmation(db, member)
            return payload

    def test_home_cold_parity_hot_cache_role_isolation_and_external_invalidation(self):
        # Seed diverse meetings: ended, deleting, delete_failed, with questions/docs/superseded/pending
        with self.store.transaction() as db:
            _seed_meeting_row(
                self.store, db, mid="m-h1", project_id=self.project_id, state="ended",
                title="会议一", created_at=1000.0, output_root=str(self.out_dir),
                base_files={"transcript": {"state": "saved"}, "summary": {"state": "pending"}},
                recordings=[{"id": "ep1:mic", "state": "saved"}, {"id": "ep1:sys", "state": "partial"}],
                extra={
                    "summary": {"state": "ready", "result": {"short": "ok"}, "result_hash": "abc", "term_corrections": ["x"]},
                    "claim_audit": {"state": "ready"},
                    "permissions": {"model": True, "search_recipient": "secret-r", "search_grant_id": "g1", "updated_at": 1},
                },
            )
            _seed_meeting_row(
                self.store, db, mid="m-h2", project_id=self.project_id, state="ended",
                title="会议二", created_at=1100.0, output_root=str(self.out_dir),
            )
            _seed_meeting_row(
                self.store, db, mid="m-del", project_id=self.project_id, state="delete_failed",
                title="删除失败会议", created_at=1200.0, output_root=str(self.out_dir),
            )
            # Questions & documents (including superseded and pending)
            self.store._put(db, "wb_question", "q-1", {
                "id": "q-1", "meeting_id": "m-h1", "title": "问题一", "state": "completed",
                "origin": "manual", "manual_requested": True, "created_at": 1005.0, "updated_at": 1500.0,
            })
            self.store._put(db, "wb_question", "q-2", {
                "id": "q-2", "meeting_id": "m-h2", "title": "问题二", "state": "completed",
                "origin": "coordinator", "created_at": 1105.0, "updated_at": None,
            })
            self.store._put(db, "wb_document", "d-1", {
                "id": "d-1", "meeting_id": "m-h1", "question_id": "q-1", "question_version": 1,
                "state": "superseded", "basis_stale": False, "created_at": 1010.0,
            })
            self.store._put(db, "wb_document", "d-2", {
                "id": "d-2", "meeting_id": "m-h1", "question_id": "q-1", "question_version": 2,
                "state": "saved", "basis_stale": False, "created_at": 1020.0,
            })
            self.store._put(db, "wb_document", "d-3", {
                "id": "d-3", "meeting_id": "m-h2", "question_id": "q-2", "question_version": 1,
                "state": "pending", "basis_stale": True, "created_at": 1120.0,
            })

        # 1) Exact parity for BOTH owner and member (including unsaved doc readiness block!)
        owner_expected = self._legacy_home(self.owner)
        member_expected = self._legacy_home(self.member)
        owner_actual = self.wb.home(self.owner)
        member_actual = self.wb.home(self.member)
        self.assertEqual(owner_actual, owner_expected)
        self.assertEqual(member_actual, member_expected)
        self.assertFalse(owner_actual["update_readiness"]["can_install"])
        self.assertIn("文档未保存", owner_actual["update_readiness"]["reason"])

        # Strict cross-role isolation
        self.assertIn("feishu_needs_confirmation", owner_actual)
        self.assertNotIn("feishu_needs_confirmation", member_actual)
        self.assertEqual(len(owner_actual["deletion_status"]), 1)
        self.assertEqual(member_actual["deletion_status"], [])
        m_h1_member = next(m for m in member_actual["meetings"] if m["id"] == "m-h1")
        self.assertNotIn("claim_audit", m_h1_member)
        self.assertNotIn("search_recipient", m_h1_member["permissions"])
        self.assertNotIn("term_corrections", m_h1_member["summary"])

        # 2) Hot hit skips DB read_transaction AND returns tamper-proof deep copy
        owner_actual["meetings"][0]["title"] = "MUTATED_BY_CALLER"
        owner_actual["capabilities"]["topics_enabled"] = True
        with patch.object(self.store, "read_transaction", side_effect=AssertionError("expected hot cache hit")):
            owner_hit = self.wb.home(self.owner)
            member_hit = self.wb.home(self.member)
        self.assertEqual(owner_hit, owner_expected)
        self.assertEqual(member_hit, member_expected)

        # 3) Capabilities mutation immediately invalidates cache
        self.wb.capabilities["topics_enabled"] = True
        owner_caps_changed = self.wb.home(self.owner)
        self.assertTrue(owner_caps_changed["capabilities"]["topics_enabled"])
        self.assertEqual(owner_caps_changed, self._legacy_home(self.owner))

        # 4) In-process write immediately invalidates cache
        with self.store.transaction() as db:
            d3 = self.store._get(db, "wb_document", "d-3")
            d3["state"] = "saved"
            self.store._put(db, "wb_document", "d-3", d3)
        owner_after_save = self.wb.home(self.owner)
        self.assertTrue(owner_after_save["update_readiness"]["can_install"])
        self.assertEqual(owner_after_save, self._legacy_home(self.owner))

        # 5) External out-of-process SQLite commit immediately invalidates cache
        ext = sqlite3.connect(str(self.store.path))
        try:
            raw = ext.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id='m-h2'").fetchone()[0]
            doc = json.loads(raw)
            doc["title"] = "外部改名会议二"
            ext.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id='m-h2'", (encode(doc),))
            ext.commit()
        finally:
            ext.close()
        owner_ext = self.wb.home(self.owner)
        titles = {m["id"]: m["title"] for m in owner_ext["meetings"]}
        self.assertEqual(titles["m-h2"], "外部改名会议二")

        # 6) Role demotion / disable immediately fails closed
        with self.store.transaction() as db:
            mem = self.store._get(db, "member", self.member["id"])
            mem["enabled"] = False
            self.store._put(db, "member", self.member["id"], mem)
        with self.assertRaises(LiveError):
            self.wb.home(self.member)

        # 7) Bounded LRU maxsize=32
        for i in range(40):
            self.wb.capabilities["settings_revision"] = i + 1
            self.wb.home(self.owner)
        with self.wb._home_cache_lock:
            self.assertLessEqual(len(self.wb._home_cache), 32)

    # ------------------------------------------------------------------
    # 3. Target 2: references/search DF>250 high-freq + DF<=250 rare parity
    # ------------------------------------------------------------------
    def test_references_search_high_freq_and_rare_exact_parity(self):
        m_target = self.wb.create(self.owner, NewMeeting(title="资料检索主会", data_scope="synthetic"))
        mid = m_target["id"]
        refs = MeetingReferences(self.wb)

        # Build >2000 chunks in target meeting + extra meetings so global DF > 250 for "核心方案"
        # and include tied created_at timestamps, non-ASCII cased text, and a rare word "量子密钥Z99"
        with self.store.transaction() as db:
            docs = [
                ("doc-a", mid, "a.md", 800, 100.0),
                ("doc-b", mid, "b.md", 800, 100.0),  # intentional tie on created_at!
                ("doc-c", mid, "c.md", 700, 200.0),
                ("doc-other", "m-other-ref", "other.md", 400, 50.0),
            ]
            rowid = 1
            for doc_id, d_mid, fname, cnt, ts in docs:
                db.execute(
                    "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                    (doc_id, d_mid, fname, cnt, ts, ""),
                )
                rows = []
                for ord_i in range(cnt):
                    extra = ""
                    if d_mid == mid and doc_id == "doc-c" and ord_i in (10, 500):
                        extra = " 量子密钥Z99"
                    if d_mid == mid and ord_i % 50 == 0:
                        extra += " CaféÉCOLE"
                    if d_mid == mid and ord_i % 70 == 0:
                        extra += ' quote "OR" match'
                    txt = f"{fname} 段落{ord_i} 核心方案评审指标{extra}"
                    rows.append((rowid, d_mid, doc_id, f"c-{ord_i}", ord_i, f"第{ord_i+1}段", txt))
                    rowid += 1
                db.executemany(
                    "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) "
                    "VALUES(?,?,?,?,?,?,?)",
                    rows,
                )
                db.executemany(
                    "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) "
                    "VALUES(?,?,?,?,?,?,?)",
                    rows,
                )
            db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")

        def fts_reference(query):
            term = '"' + query.replace('"', '""') + '"'
            with self.store.read_transaction(fenced=True) as db:
                rows = [
                    dict(r)
                    for r in db.execute(
                        """SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                           FROM wb_local_passage p JOIN wb_local_material d
                             ON p.doc_id=d.doc_id AND p.meeting_id=d.meeting_id
                           WHERE p.meeting_id=? AND p.text MATCH ?
                           ORDER BY d.created_at, p.ordinal LIMIT 31""",
                        (mid, term),
                    )
                ]
            return rows[:30], len(rows) > 30

        for q in ("核心方案", "量子密钥Z99", "caféécole", '"OR"', "不存在的绝无仅有词XYZ"):
            res = refs.search(self.owner, mid, q)
            ref_hits, ref_more = fts_reference(q)
            self.assertEqual(res["more"], ref_more, f"more mismatch for {q!r}")
            # On tied created_at + identical ordinal (doc-a vs doc-b), compare canonicalized order by (created_at, ordinal)
            if q == "核心方案":
                self.assertEqual(len(res["hits"]), 30)
                self.assertEqual(
                    [(h["chunk_id"], h["locator_label"]) for h in res["hits"]],
                    [(h["chunk_id"], h["locator_label"]) for h in ref_hits],
                )
                self.assertEqual(
                    sorted((h["doc_id"], h["chunk_id"]) for h in res["hits"]),
                    sorted((h["doc_id"], h["chunk_id"]) for h in ref_hits),
                )
            else:
                self.assertEqual(res["hits"], ref_hits, f"hits mismatch for {q!r}")

    # ------------------------------------------------------------------
    # 4. Target 3: analyze/<job_id>/{claim,heartbeat,complete} + idempotent retry
    # ------------------------------------------------------------------
    def _create_speaker_meeting(self, mid: str, *, n_segs: int = 12) -> dict:
        mtg_dir = self.out_dir / mid
        mtg_dir.mkdir(parents=True, exist_ok=True)
        recordings = []
        for src in ("microphone", "system"):
            fp = mtg_dir / f"{src}.m4a"
            fp.write_bytes(f"SYNTH-{mid}-{src}".encode() * 128)
            recordings.append({
                "id": f"ep1:{src}",
                "epoch": "ep1",
                "source": src,
                "state": "saved",
                "path": f"{mid}/{src}.m4a",
                "duration_ms": max(10_000, n_segs * 4000),
                "identity": file_identity(fp),
            })
        meeting = {
            "id": mid,
            "project_id": self.project_id,
            "title": f"声纹合成会 {mid}",
            "state": "active",
            "mode": "real",
            "data_scope": "synthetic",
            "input_kind": "live",
            "folder": mid,
            "directory": mid,
            "output_root": str(self.out_dir),
            "created_at": self.clock,
            "updated_at": self.clock,
            "generation": 1,
            "recordings": recordings,
            "merged_audio": {},
            "capture_epochs": {"ep1": {"state": "recording", "sources": ["microphone", "system"]}},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            mstate = SpeakerLocalService._empty_meeting_state(meeting, self.owner["id"], {"live_suggestions_enabled": True})
            mstate["enabled"] = True
            mstate["capture_grants"] = {"ep1": {"full": True, "sources": ["microphone", "system"]}}
            self.store._put(db, MEETING_KIND, mid, mstate)
            for i in range(n_segs):
                sid = f"seg-{i:04d}"
                src = "microphone" if i % 2 == 0 else "system"
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "id": sid,
                    "meeting_id": mid,
                    "segment_id": sid,
                    "type": "transcript.final",
                    "revision": 1,
                    "acoustic_revision": 1,
                    "capture_epoch": "ep1",
                    "source": src,
                    "stream_id": f"{src}-ep1",
                    "audio_start_ms": i * 4000,
                    "audio_end_ms": i * 4000 + 3200,
                    "text": f"合成发言第{i:04d}句内容",
                    "event_seq": i + 1,
                    "received_at": self.clock + i,
                })
        return meeting

    def test_analyze_job_lifecycle_and_idempotent_complete(self):
        self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True, auto_enable_new_meetings=True))
        self._create_speaker_meeting("m-job-1", n_segs=6)
        from live.speaker_local import MeetingAnalyzeRequest
        pre_view = self.sl.meeting_view(self.owner, "m-job-1")
        triggered = self.sl.trigger_analysis(
            self.owner,
            "m-job-1",
            MeetingAnalyzeRequest(include_history=True, expected_consent_token=pre_view["consent_token"]),
        )
        job_id = triggered["analysis"]["job_id"]
        self.assertEqual(triggered["analysis"]["state"], "queued")

        claimed = self.sl.claim_analysis(self.agent, job_id)
        claim_token = claimed["claim_token"]
        self.assertEqual(claimed["meeting_id"], "m-job-1")

        hb = self.sl.heartbeat_analysis(self.agent, job_id, NativeAnalyzeHeartbeat(claim_token=claim_token))
        self.assertTrue(hb["ok"])

        segs_payload = [
            NativeAnalyzedSegment(
                segment_id=f"seg-{i:04d}",
                source="microphone" if i % 2 == 0 else "system",
                quality="speech",
                group="G1" if i % 2 == 0 else "G2",
                voiced_ms=2600,
            )
            for i in range(6)
        ]
        done = self.sl.complete_analysis(
            self.agent,
            job_id,
            NativeAnalyzeComplete(ok=True, claim_token=claim_token, segments=segs_payload),
        )
        self.assertTrue(done["ok"])
        self.assertEqual(done["state"], "completed")

        # Idempotent retry after job left queued/running hits idx_spk_analysis_job_id directly
        retry_done = self.sl.complete_analysis(
            self.agent,
            job_id,
            NativeAnalyzeComplete(ok=True, claim_token=claim_token, segments=segs_payload),
        )
        self.assertTrue(retry_done["ok"])
        self.assertEqual(retry_done["state"], "completed")

    # ------------------------------------------------------------------
    # 5. Target 4: Feishu recent / list_receipts / expire parity
    # ------------------------------------------------------------------
    def test_receipt_expiry_handles_missing_and_incompatible_partial_indexes(self):
        now = time.time()
        for variant in ("missing", "different_predicate"):
            with self.subTest(variant=variant):
                with self.store.transaction() as db:
                    db.execute("DROP INDEX IF EXISTS idx_feishu_receipt_exp")
                    if variant == "different_predicate":
                        db.execute(
                            """CREATE INDEX idx_feishu_receipt_exp ON records(json_extract(data,'$.expires_at'))
                               WHERE kind='wb_feishu_deleted_receipt' AND json_extract(data,'$.closed_at') IS NOT NULL"""
                        )
                    for rid, deadline in (("old", now - 30), ("live", now + 3600), ("unbounded", None)):
                        self.store._put(db, RECEIPT, rid, {
                            "id": rid, "project_id": self.project_id, "expires_at": deadline,
                        })
                    self.store._put(db, FEISHU_JOB, "preserved", {"id": "preserved", "expires_at": now - 30})
                FeishuSync(self.store, _DummyFeishuCLI())
                with self.store.transaction() as db:
                    def check_rows():
                        ids = {r[0] for r in db.execute("SELECT id FROM records WHERE kind=?", (RECEIPT,))}
                        self.assertEqual(ids, {"live", "unbounded"})
                        self.assertIsNotNone(db.execute(
                            "SELECT 1 FROM records WHERE kind=? AND id='preserved'", (FEISHU_JOB,)
                        ).fetchone())

                    check_rows()
                    self.store._put(db, RECEIPT, "late", {"id": "late", "expires_at": now - 10})
                    expire_receipts(db)
                    check_rows()

    def test_feishu_recent_receipts_and_expire_parity(self):
        now = time.time()
        with self.store.transaction() as db:
            for i in range(80):
                self.store._put(db, FEISHU_JOB, f"job-{i:03d}", {
                    "id": f"job-{i:03d}",
                    "project_id": self.project_id,
                    "title": f"任务{i}",
                    "state": "sent",
                    "stage": "document",
                    "created_at": now - (100 - i),
                    "updated_at": now - (100 - i),
                })
            for i in range(10):
                self.store._put(db, RECEIPT, f"rec-live-{i}", {
                    "id": f"rec-live-{i}",
                    "project_id": self.project_id,
                    "document": "received",
                    "message": "stopped",
                    "deleted_at": now - i * 10,
                    "expires_at": now + 3600 + i,
                })
            for i in range(5):
                self.store._put(db, RECEIPT, f"rec-exp-{i}", {
                    "id": f"rec-exp-{i}",
                    "project_id": self.project_id,
                    "document": "stopped",
                    "message": "stopped",
                    "deleted_at": now - 9000 - i,
                    "expires_at": now - 10 - i,
                })

        recent = self.feishu.recent(self.owner)
        self.assertEqual(len(recent), 50)
        self.assertEqual([j["id"] for j in recent[:3]], ["job-079", "job-078", "job-077"])

        receipts = list_receipts(self.store, self.owner)
        self.assertEqual(len(receipts), 10)
        self.assertEqual([r["id"] for r in receipts[:3]], ["rec-live-0", "rec-live-1", "rec-live-2"])

        with self.store.transaction() as db:
            expire_receipts(db)
            remaining = {r[0] for r in db.execute("SELECT id FROM records WHERE kind=?", (RECEIPT,))}
        self.assertEqual(len(remaining), 10)
        self.assertTrue(all(rid.startswith("rec-live-") for rid in remaining))

    # ------------------------------------------------------------------
    # 6. Target 5: speaker-local meeting_view watermark LRU + named_export parity
    # ------------------------------------------------------------------
    def test_speaker_local_meeting_view_cache_invalidation_matrix_and_named_export_parity(self):
        self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True, auto_enable_new_meetings=True))
        self._create_speaker_meeting("m-sl-a", n_segs=10)
        self._create_speaker_meeting("m-sl-b", n_segs=4)

        # Seed speaker groups, confirmed labels, overlap, and profile
        pid = secrets.token_hex(16)
        sid_sample = secrets.token_hex(16)
        with self.store.transaction() as db:
            self.store._put(db, PROFILE_KIND, pid, {
                "project_id": self.project_id,
                "owner_id": self.owner["id"],
                "display_name": "张工",
                "state": "active",
                "version": 1,
                "created_at": self.clock,
                "updated_at": self.clock,
            })
            self.store._put(db, SAMPLE_KIND, sid_sample, {
                "project_id": self.project_id,
                "owner_id": self.owner["id"],
                "profile_id": pid,
                "state": "active",
                "model_generation": DEFAULT_MODEL_GENERATION,
                "physical_version": 1,
                "version": 1,
                "expires_at": self.clock + 100.0,
            })
            ms = self.store._get(db, MEETING_KIND, "m-sl-a")
            for i in range(10):
                seg_id = f"seg-{i:04d}"
                if i == 9:
                    ms["segments"][seg_id] = {
                        "quality": "overlap", "group": None, "voiced_ms": 2000,
                        "basis": ["ep1", "system", i * 4000, i * 4000 + 3200], "acoustic_revision": 1,
                    }
                else:
                    ms["segments"][seg_id] = {
                        "quality": "clean", "group": "G1" if i % 2 == 0 else "G2", "voiced_ms": 2800,
                        "basis": ["ep1", "microphone" if i % 2 == 0 else "system", i * 4000, i * 4000 + 3200],
                        "acoustic_revision": 1,
                    }
            ms["confirmed_segments"]["seg-0000"] = {
                "display_name": "张工", "profile_id": pid,
                "basis": ["ep1", "microphone", 0, 3200], "acoustic_revision": 1, "provenance": "manual",
            }
            ms["group_labels"]["G2"] = {"display_name": "李工", "profile_id": None, "confirmed": False}
            ms["version"] = 2
            self.store._put(db, MEETING_KIND, "m-sl-a", ms)

        # Warm cache for m-sl-a
        meta1 = {}
        v1 = self.sl.meeting_view(self.owner, "m-sl-a", meta_out=meta1)
        self.assertEqual(v1["segments"]["seg-0000"]["display_name"], "张工")
        self.assertEqual(v1["active_profile_count"], 1)

        # Unrelated writes (other meeting segment, wb_question, feishu job) MUST NOT miss cache!
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", "m-sl-b:seg-extra", {
                "id": "seg-extra", "meeting_id": "m-sl-b", "segment_id": "seg-extra",
                "type": "transcript.final", "revision": 1, "text": "另一场会议新发言", "event_seq": 99,
            })
            self.store._put(db, "wb_question", "q-unrelated", {
                "id": "q-unrelated", "meeting_id": "m-sl-b", "title": "无关问题", "state": "queued",
                "origin": "manual", "created_at": self.clock, "updated_at": self.clock,
            })
        # Mutate returned copy to verify tamper-proof isolation
        v1["segments"]["seg-0000"]["display_name"] = "CORRUPTED"
        meta2 = {}
        with patch.object(self.sl, "_project_meeting_view", side_effect=AssertionError("should hit per-meeting cache")):
            v2 = self.sl.meeting_view(self.owner, "m-sl-a", meta_out=meta2)
        self.assertEqual(v2["segments"]["seg-0000"]["display_name"], "张工")
        self.assertEqual(meta2["meeting_version"], meta1["meeting_version"])

        # Same-length segment revision in THIS meeting MUST immediately invalidate via wb_speaker_dep_seq!
        with self.store.transaction() as db:
            seg0 = self.store._get(db, "wb_segment", "m-sl-a:seg-0000")
            seg0["acoustic_revision"] = 2  # same length text, acoustic_revision changed -> reconciles confirmed!
            self.store._put(db, "wb_segment", "m-sl-a:seg-0000", seg0)
        v_ac = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertNotEqual(v_ac["segments"]["seg-0000"].get("state"), "confirmed")

        # Restore acoustic_revision=1 and verify disputed + retracted invalidation
        with self.store.transaction() as db:
            seg0 = self.store._get(db, "wb_segment", "m-sl-a:seg-0000")
            seg0["acoustic_revision"] = 1
            self.store._put(db, "wb_segment", "m-sl-a:seg-0000", seg0)
        v_restored = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertEqual(v_restored["segments"]["seg-0000"]["state"], "confirmed")

        with self.store.transaction() as db:
            seg1 = self.store._get(db, "wb_segment", "m-sl-a:seg-0001")
            seg1["transcript_disputed"] = True
            self.store._put(db, "wb_segment", "m-sl-a:seg-0001", seg1)
        v_disp = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertNotIn("seg-0001", v_disp["segments"])

        with self.store.transaction() as db:
            seg2 = self.store._get(db, "wb_segment", "m-sl-a:seg-0002")
            seg2["retracted"] = True
            self.store._put(db, "wb_segment", "m-sl-a:seg-0002", seg2)
        v_retr = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertNotIn("seg-0002", v_retr["segments"])

        # Profile rename immediately invalidates
        with self.store.transaction() as db:
            prof = self.store._get(db, PROFILE_KIND, pid)
            prof["display_name"] = "张总"
            prof["version"] = 2
            self.store._put(db, PROFILE_KIND, pid, prof)
        v_ren = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertEqual(v_ren["segments"]["seg-0000"]["display_name"], "张总")

        # On-disk audio removal/restoration immediately invalidates tracks_sig (can_analyze -> False -> True)
        mic_path = self.out_dir / "m-sl-a" / "microphone.m4a"
        backup_path = self.out_dir / "m-sl-a" / "microphone.m4a.bak"
        mic_path.rename(backup_path)
        v_no_audio = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertFalse(v_no_audio["can_analyze"])
        backup_path.rename(mic_path)
        v_re_audio = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertTrue(v_re_audio["can_analyze"])

        # Vault health report immediately invalidates
        with self.store.read_transaction() as db:
            v_dig, _ = self.sl._compute_vault_cohort_digest(db, self.project_id, self.owner["id"], self.sl._settings_in(db))
        self.sl.record_vault_health(self.agent, NativeVaultHealthReport(
            vault_cohort_digest=v_dig, status="key_unavailable", unsigned_standard_workspace=False, colliding_profiles=[],
        ))
        v_vh = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertIsNotNone(v_vh["vault_warning"])

        # Sample wall-clock expiry + rollback invalidates immediately
        self.clock += 200.0
        v_exp = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertEqual(v_exp["active_profile_count"], 0)
        self.clock -= 150.0
        v_back = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertEqual(v_back["active_profile_count"], 1)

        # External out-of-process SQLite commit immediately invalidates
        ext = sqlite3.connect(str(self.store.path))
        try:
            raw = ext.execute("SELECT data FROM records WHERE kind=? AND id=?", (MEETING_KIND, "m-sl-a")).fetchone()[0]
            doc = json.loads(raw)
            doc["enabled"] = False
            ext.execute("UPDATE records SET data=? WHERE kind=? AND id=?", (encode(doc), MEETING_KIND, "m-sl-a"))
            ext.commit()
        finally:
            ext.close()
        v_ext = self.sl.meeting_view(self.owner, "m-sl-a")
        self.assertFalse(v_ext["enabled"])

        # Re-enable and verify named_export byte-for-byte parity vs include_tokens=True + single _meeting_segments pass!
        with self.store.transaction() as db:
            doc = self.store._get(db, MEETING_KIND, "m-sl-a")
            doc["enabled"] = True
            self.store._put(db, MEETING_KIND, "m-sl-a", doc)

        orig_proj = self.sl._project_meeting_view
        def _force_full_tokens(*args, **kwargs):
            kwargs["include_tokens"] = True
            return orig_proj(*args, **kwargs)

        with patch.object(self.sl, "_project_meeting_view", side_effect=_force_full_tokens):
            expected_export = self.sl.named_export(self.owner, "m-sl-a")

        seg_calls = [0]
        orig_segs = self.sl._meeting_segments
        def _count_segs(*args, **kwargs):
            seg_calls[0] += 1
            return orig_segs(*args, **kwargs)

        with patch.object(self.sl, "_meeting_segments", side_effect=_count_segs):
            actual_export = self.sl.named_export(self.owner, "m-sl-a")

        self.assertEqual(actual_export, expected_export)
        self.assertEqual(seg_calls[0], 1)
        self.assertIn("张总", actual_export["content"])
        self.assertNotIn("李工", actual_export["content"])  # tentative group must stay anonymous!
        self.assertIn("多人同时发言", actual_export["content"])

    # ------------------------------------------------------------------
    # 7. Target 6: business-memory _view_cache decoupled from unrelated writes
    # ------------------------------------------------------------------
    def test_memory_source_counts_survive_balanced_cross_meeting_edits(self):
        bm = self.wb.business_memory
        recipient = "model-r4-synth"
        bm.configure(self.owner, recipient, True, realtime=True, history=True, artifact_contract=1)
        mids = []
        for name, text in (("一", "同一份长记录"), ("二", "短记录")):
            mid = self.wb.create(self.owner, NewMeeting(title="合成会议" + name, data_scope="synthetic"))["id"]
            self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text=text))
            self.wb.control(self.owner, mid, "end")
            mids.append(mid)

        def lengths():
            rows = bm.settings(self.owner, recipient)["sources"]
            by_mid = {s["meeting_id"]: s["transcript_chars"] for s in rows}
            return [by_mid[mid] for mid in mids]

        before = lengths()
        self.assertGreater(before[0], before[1])
        # A batch rewrite of source rows can leave the global segment count,
        # text length and max event sequence unchanged.
        with self.store.transaction() as db:
            for mid, text in zip(mids, ("短记录", "同一份长记录")):
                (segment,) = self.store._all_by_meeting(db, "wb_segment", mid)
                sid = mid + ":" + segment["id"]
                segment["text"] = text
                self.store._put(db, "wb_segment", sid, segment)
        self.assertEqual(lengths(), before[::-1])

    def test_business_memory_view_cache_hits_across_unrelated_writes_and_invalidates_precisely(self):
        bm = self.wb.business_memory
        recipient = "model-r4-synth"
        bm.configure(self.owner, recipient, True, realtime=True, history=True, artifact_contract=1)
        m = self.wb.create(self.owner, NewMeeting(title="记忆解耦测试会", data_scope="synthetic"))
        self.wb.utterance(self.owner, m["id"], Utterance(segment_id="s1", text="星桥引擎采用双活切换。"))
        bm.edit(self.owner, {
            "kind": "rule", "subject": "星桥引擎", "key": "切换策略",
            "text": "星桥引擎默认采用双活切换", "effective_on": "2026-08-01",
        })

        # Warm _view_cache
        v1 = bm.settings(self.owner, recipient)
        self.assertEqual(len(v1["entries"]), 1)

        # Perform 25 unrelated in-process writes (questions, docs, feishu jobs, interim, speaker state)
        wv_before = self.store.write_version
        for i in range(10):
            with self.store.transaction() as db:
                self.store._put(db, "wb_segment", f"{m['id']}:int-{i}", {
                    "id": f"int-{i}", "meeting_id": m["id"], "segment_id": f"int-{i}",
                    "type": "transcript.interim", "revision": 1, "text": f"临时草稿{i}", "event_seq": 100 + i,
                })
        with self.store.transaction() as db:
            for i in range(5):
                self.store._put(db, "wb_question", f"qu-{i}", {
                    "id": f"qu-{i}", "meeting_id": m["id"], "title": f"无关问题{i}", "state": "queued",
                    "origin": "manual", "created_at": self.clock + i, "updated_at": self.clock + i,
                })
                self.store._put(db, FEISHU_JOB, f"fju-{i}", {
                    "id": f"fju-{i}", "project_id": self.project_id, "state": "sent",
                    "created_at": self.clock + i, "updated_at": self.clock + i, "title": f"F{i}",
                })
        self.assertGreater(self.store.write_version, wv_before)

        # _view_cache MUST HIT despite write_version advancing!
        with patch.object(bm, "_preload_project_validation_caches", side_effect=AssertionError("cache should hit")):
            v2 = bm.settings(self.owner, recipient)
        self.assertEqual(v2, v1)

        # New transcript.final in active meeting changes transcript_chars -> MUST invalidate!
        self.wb.utterance(self.owner, m["id"], Utterance(segment_id="s2", text="新增正式转写段落改变字数。"))
        v3 = bm.settings(self.owner, recipient)
        src1 = next(s for s in v1["sources"] if s["meeting_id"] == m["id"])
        src3 = next(s for s in v3["sources"] if s["meeting_id"] == m["id"])
        self.assertGreater(src3["transcript_chars"], src1["transcript_chars"])

        # Relevant business memory edit -> MUST invalidate!
        bm.edit(self.owner, {
            "kind": "term", "subject": "星海总线", "key": "简称",
            "text": "星海总线简称XH", "effective_on": "2026-08-01",
        })
        v4 = bm.settings(self.owner, recipient)
        self.assertEqual(len(v4["entries"]), 2)

        # External out-of-process SQLite commit (even after dropping triggers!) -> MUST invalidate!
        ext = sqlite3.connect(str(self.store.path))
        try:
            ext.execute("DROP TRIGGER IF EXISTS trg_bm_seg_ref_dirty_ins")
            ext.execute("DROP TRIGGER IF EXISTS trg_bm_seg_ref_dirty_upd")
            ext.execute(
                "UPDATE records SET data=json_set(data,'$.enabled',json('false')) "
                "WHERE kind='wb_business_memory_settings' AND id=?",
                (self.project_id,),
            )
            ext.commit()
        finally:
            ext.close()
        v5 = bm.settings(self.owner, recipient)
        self.assertFalse(v5["enabled"])

    # ------------------------------------------------------------------
    # 8. 4 Harsh Conditions:
    #    (a) Large scale (500 meetings + 50,000 passages + 5,000 feishu jobs + 5,000-seg active meeting)
    #    (b) Constrained device (PRAGMA cache_size=-256)
    #    (c) Concurrent interleaved read/write + external out-of-process DB commit
    #    (d) Exception/rollback zero cache pollution
    # ------------------------------------------------------------------
    def test_four_harsh_conditions_and_scale(self):
        now = self.clock
        self.sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True, auto_enable_new_meetings=True))
        bm = self.wb.business_memory
        recipient = "model-r4-harsh"
        bm.configure(self.owner, recipient, True, realtime=True, history=True, artifact_contract=1)
        bm.edit(self.owner, {
            "kind": "rule", "subject": "星塔集群", "key": "限流",
            "text": "星塔集群单节点限流500QPS", "effective_on": "2026-08-01",
        })

        # (a) Large scale: 500 meetings, 50,000 passages (across 20 meetings, target meeting has 2,500 chunks),
        #     5,000 feishu jobs, 300 feishu receipts, 5,000-segment active speaker meeting
        target_ref_mid = "m-scale-000"
        target_spk_mid = "m-scale-001"
        mtg_dir = self.out_dir / target_spk_mid
        mtg_dir.mkdir(parents=True, exist_ok=True)
        mic_fp = mtg_dir / "microphone.m4a"
        mic_fp.write_bytes(b"SYNTHSCALE" * 128)
        mic_ident = file_identity(mic_fp)

        with self.store.transaction() as db:
            # 500 meetings + 1000 questions + 500 docs
            m_rows = []
            q_rows = []
            d_rows = []
            spk_m_rows = []
            for i in range(500):
                mid = f"m-scale-{i:03d}"
                is_spk = mid == target_spk_mid
                m_doc = {
                    "id": mid,
                    "project_id": self.project_id,
                    "title": f"规模合成会议{i:03d}",
                    "state": "active" if is_spk else "ended",
                    "mode": "real",
                    "data_scope": "synthetic",
                    "input_kind": "live",
                    "folder": mid,
                    "directory": mid,
                    "output_root": str(self.out_dir),
                    "created_at": now - (600 - i),
                    "updated_at": now - (600 - i),
                    "ended_at": 0 if is_spk else now - (500 - i),
                    "generation": 1,
                    "research_paused": False,
                    "coordinator_state": "idle",
                    "permissions": {"model": True, "updated_at": 1},
                    "capture": {"status": "recording" if is_spk else "stopped", "updated_at": now - i},
                    "recordings": (
                        [{
                            "id": "ep1:microphone", "epoch": "ep1", "source": "microphone",
                            "state": "saved", "path": f"{target_spk_mid}/microphone.m4a",
                            "duration_ms": 20_000_000, "identity": mic_ident,
                        }]
                        if is_spk
                        else []
                    ),
                    "base_files": {},
                    "merged_audio": {},
                    "summary": {"state": "idle"},
                }
                m_rows.append(("wb_meeting", mid, encode(m_doc)))
                for qj in range(2):
                    qid = f"qs-{i:03d}-{qj}"
                    q_rows.append(("wb_question", qid, encode({
                        "id": qid, "meeting_id": mid, "title": f"问题{i}-{qj}", "state": "completed",
                        "origin": "manual", "created_at": now - i, "updated_at": now - i,
                    })))
                d_rows.append(("wb_document", f"ds-{i:03d}", encode({
                    "id": f"ds-{i:03d}", "meeting_id": mid, "question_id": f"qs-{i:03d}-0",
                    "question_version": 1, "state": "saved", "basis_stale": False, "created_at": now - i,
                })))
                spk_m_rows.append((MEETING_KIND, mid, encode({
                    "schema_version": 3, "project_id": self.project_id, "owner_id": self.owner["id"],
                    "meeting_id": mid, "enabled": is_spk, "match_enabled": True,
                    "match_gen": 1, "consent_gen": 1, "version": 1, "live_gen": 0, "analysis_gen": 0,
                    "active_live_session": None,
                    "analysis_job": {"state": "completed", "job_id": f"{i + 1:032x}"},
                    "segments": {}, "confirmed_segments": {}, "group_labels": {},
                    "segment_overrides": {}, "group_suggestions": {}, "legacy_review_groups": {},
                    "legacy_review_segments": {}, "rejection_records": [], "capture_grants": {},
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", m_rows)
            db.executemany("INSERT INTO records VALUES(?,?,?)", q_rows)
            db.executemany("INSERT INTO records VALUES(?,?,?)", d_rows)
            db.executemany("INSERT INTO records VALUES(?,?,?)", spk_m_rows)

            # 5,000 segments in target_spk_mid
            seg_rows = []
            spk_segs = {}
            for si in range(5000):
                sid = f"s-{si:04d}"
                seg_rows.append(("wb_segment", f"{target_spk_mid}:{sid}", encode({
                    "id": sid, "meeting_id": target_spk_mid, "segment_id": sid,
                    "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                    "capture_epoch": "ep1", "source": "microphone", "stream_id": "mic-ep1",
                    "audio_start_ms": si * 4000, "audio_end_ms": si * 4000 + 3000,
                    "text": f"超大会议第{si:04d}句合成转写正文", "event_seq": si + 1, "received_at": now + si,
                })))
                spk_segs[sid] = {
                    "quality": "clean", "group": f"G{si % 5}", "voiced_ms": 2600,
                    "basis": ["ep1", "microphone", si * 4000, si * 4000 + 3000], "acoustic_revision": 1,
                }
            db.executemany("INSERT INTO records VALUES(?,?,?)", seg_rows)
            ms_big = self.store._get(db, MEETING_KIND, target_spk_mid)
            ms_big["segments"] = spk_segs
            ms_big["confirmed_segments"]["s-0000"] = {
                "display_name": "王工", "profile_id": None,
                "basis": ["ep1", "microphone", 0, 3000], "acoustic_revision": 1, "provenance": "manual",
            }
            self.store._put(db, MEETING_KIND, target_spk_mid, ms_big)

            # 5,000 Feishu jobs + 300 Feishu receipts (100 expired, 200 live relative to wall-clock time.time())
            wall_now = time.time()
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (FEISHU_JOB, f"fjs-{i:05d}", encode({
                        "id": f"fjs-{i:05d}", "project_id": self.project_id, "state": "sent",
                        "stage": "document", "created_at": wall_now - (6000 - i), "updated_at": wall_now - (6000 - i),
                        "title": f"飞书同步{i}",
                    }))
                    for i in range(5000)
                ],
            )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (RECEIPT, f"frs-{i:04d}", encode({
                        "id": f"frs-{i:04d}", "project_id": self.project_id,
                        "document": "received", "message": "stopped",
                        "deleted_at": wall_now - i,
                        "expires_at": wall_now - 100.0 if i < 100 else wall_now + 7200.0,
                    }))
                    for i in range(300)
                ],
            )

            # 50,000 local reference passages across 20 meetings (2,500 chunks per meeting)
            rowid = 1
            for mi in range(20):
                rmid = f"m-scale-{mi:03d}"
                did = f"doc-scale-{mi:03d}"
                db.execute("INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)", (did, rmid, f"spec-{mi}.md", 2500, float(mi + 1), ""))
                p_rows = [
                    (
                        rowid + ci, rmid, did, f"c-{ci}", ci, f"P{ci}",
                        f"规模参考文档{mi}第{ci}段 高频架构方案说明" + (" 唯一暗标RARE888" if (mi == 0 and ci == 1234) else ""),
                    )
                    for ci in range(2500)
                ]
                rowid += 2500
                db.executemany(
                    "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                    p_rows,
                )
                db.executemany(
                    "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                    p_rows,
                )
            db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=0 WHERE id=1")
            db.execute("ANALYZE")

        # Exercise both readers with a 256 KiB cache. Only the fenced reader
        # is allowed to inspect the meeting's local document index.
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
        with self.store.read_transaction(fenced=True) as db:
            db.execute("PRAGMA cache_size=-256")
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_local_passage_meta").fetchone()[0], 50_000)

        # Verify all 6 optimized paths on the 500-meeting / 50k-passage / 5k-job / 5k-seg DB
        h_cold = self.wb.home(self.owner)
        self.assertEqual(len(h_cold["meetings"]), 500)
        h_hot = self.wb.home(self.owner)
        self.assertEqual(h_hot, h_cold)

        refs = MeetingReferences(self.wb)
        hf_res = refs.search(self.owner, target_ref_mid, "高频架构方案")
        self.assertEqual(len(hf_res["hits"]), 30)
        self.assertTrue(hf_res["more"])
        rare_res = refs.search(self.owner, target_ref_mid, "唯一暗标RARE888")
        self.assertEqual(len(rare_res["hits"]), 1)
        self.assertEqual(rare_res["hits"][0]["chunk_id"], "c-1234")

        recent_jobs = self.feishu.recent(self.owner)
        self.assertEqual(len(recent_jobs), 50)
        self.assertEqual(recent_jobs[0]["id"], "fjs-04999")
        live_rcpts = list_receipts(self.store, self.owner)
        self.assertEqual(len(live_rcpts), 200)
        with self.store.transaction() as db:
            expire_receipts(db)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind=?", (RECEIPT,)).fetchone()[0], 200)

        sl_v1 = self.sl.meeting_view(self.owner, target_spk_mid)
        self.assertEqual(len(sl_v1["segments"]), 5000)
        sl_v2 = self.sl.meeting_view(self.owner, target_spk_mid)
        self.assertEqual(sl_v2, sl_v1)
        exp_md = self.sl.named_export(self.owner, target_spk_mid)
        self.assertIn("王工", exp_md["content"])

        bm_v1 = bm.settings(self.owner, recipient)
        self.assertEqual(len(bm_v1["sources"]), 500)
        bm_v2 = bm.settings(self.owner, recipient)
        self.assertEqual(bm_v2, bm_v1)

        # (c) Concurrent interleaved read/write + external out-of-process DB commit
        errors = []
        stop = threading.Event()

        def reader_worker():
            try:
                for _ in range(10):
                    if stop.is_set():
                        break
                    self.wb.home(self.owner)
                    self.sl.meeting_view(self.owner, target_spk_mid)
                    bm.settings(self.owner, recipient)
            except Exception as exc:
                errors.append(exc)

        def writer_worker():
            try:
                for idx in range(5):
                    with self.store.transaction() as db:
                        self.store._put(db, "wb_question", f"q-conc-{idx}", {
                            "id": f"q-conc-{idx}", "meeting_id": target_ref_mid, "title": f"并发{idx}",
                            "state": "completed", "origin": "manual", "created_at": now + idx, "updated_at": now + idx,
                        })
                ext = sqlite3.connect(str(self.store.path), timeout=10)
                try:
                    raw = ext.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (target_ref_mid,)).fetchone()[0]
                    doc = json.loads(raw)
                    doc["title"] = "跨进程并发改名"
                    ext.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?", (encode(doc), target_ref_mid))
                    ext.commit()
                finally:
                    ext.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=reader_worker) for _ in range(3)]
        threads.append(threading.Thread(target=writer_worker))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        stop.set()
        self.assertEqual(errors, [], f"Concurrent errors: {errors}")
        after_conc = self.wb.home(self.owner)
        self.assertEqual(
            next(m["title"] for m in after_conc["meetings"] if m["id"] == target_ref_mid),
            "跨进程并发改名",
        )

        # (d) Exception rollback MUST leave zero cache pollution across all caches
        class _Boom(RuntimeError):
            pass

        with self.assertRaises(_Boom):
            with self.store.transaction() as db:
                doc = self.store._get(db, "wb_meeting", target_ref_mid)
                doc["title"] = "UNCOMMITTED_POISON_TITLE"
                self.store._put(db, "wb_meeting", target_ref_mid, doc)
                ms = self.store._get(db, MEETING_KIND, target_spk_mid)
                ms["enabled"] = False
                self.store._put(db, MEETING_KIND, target_spk_mid, ms)
                self.store._put(db, "wb_business_memory_entry", f"{self.project_id}:poison", {
                    "id": "poison", "version": 1, "kind": "rule", "subject": "POISON", "key": "k",
                    "scope": "", "text": "POISON", "aliases": [], "effective_on": "2026-08-01",
                    "created_at": now, "updated_at": now, "status": "active", "origin": "manual",
                    "pinned": False, "groups": [], "meeting_id": None, "superseded_on": None,
                    "superseded_by": None, "family_digest": "f", "scope_digest": "s",
                })
                raise _Boom()

        h_clean = self.wb.home(self.owner)
        self.assertEqual(
            next(m["title"] for m in h_clean["meetings"] if m["id"] == target_ref_mid),
            "跨进程并发改名",
        )
        self.assertTrue(self.sl.meeting_view(self.owner, target_spk_mid)["enabled"])
        bm_clean = bm.settings(self.owner, recipient)
        self.assertFalse(any(e["id"] == "poison" for e in bm_clean["entries"]))


if __name__ == "__main__":
    unittest.main()
