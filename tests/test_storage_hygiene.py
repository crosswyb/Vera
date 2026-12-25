"""Regression suite for storage hygiene, cold payload split, deferred FTS, and worktree isolation."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from filelock import FileLock

from live.failure_diagnostics import read_historical_ledger
from live.meeting_ask_evidence import MeetingAskEvidence
from live.model_budget import ModelBudget
from live.store import GHOST_REFERENCE_TABLES, SCHEMA_USER_VERSION, LiveStore, encode
from live.workbench_cli import _resolve_env_path, compact_database
from live.workbench_contracts import NewMeeting, NewQuestion, QuestionAction, Utterance
from tests.workbench_search_fixture import create_app


class StorageHygieneTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db_path = self.root / "state.sqlite3"
        self.meetings_root = self.root / "meetings"
        self.app = create_app(self.db_path, {
            "TESTING": True,
            "WORKBENCH_ROOT": self.meetings_root,
            "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
        })
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        members = self.store.seed(fixture=True)["members"]
        self.owner, self.agent = [self.store.authenticate(m["token"]) for m in (members[0], members[-1])]
        self.addCleanup(self.store.close)

    def test_env_path_resolution_priority_and_tilde_expansion(self):
        default = Path("/default/path")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VERA_WORKBENCH_STATE_DIR", None)
            os.environ.pop("ZSJH_WORKBENCH_STATE_DIR", None)
            self.assertEqual(
                _resolve_env_path(("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"), default),
                default,
            )
        with patch.dict(os.environ, {
            "ZSJH_WORKBENCH_STATE_DIR": "/tmp/zsjh-fallback",
            "VERA_WORKBENCH_STATE_DIR": "~/vera-isolated",
        }, clear=False):
            resolved = _resolve_env_path(("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"), default)
            self.assertEqual(resolved, Path("~/vera-isolated").expanduser())

    def test_migration_v2_drops_ghosts_strips_sources_splits_summary_and_prunes_legacy_files(self):
        mig_root = self.root / "mig_case"
        mig_meetings = mig_root / "meetings"
        mig_meetings.mkdir(parents=True)
        mig_db = mig_root / "legacy.sqlite3"

        # Seed a v1 workbench first, then inject pre-v2 legacy artifacts
        app1 = create_app(mig_db, {
            "TESTING": True,
            "WORKBENCH_ROOT": mig_meetings,
            "WORKBENCH_SETTINGS_PATH": mig_root / "providers.json",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True},
        })
        wb1 = app1.extensions["workbench"]
        members = wb1.store.seed(fixture=True)["members"]
        owner1 = wb1.store.authenticate(members[0]["token"])
        m = wb1.create(owner1, NewMeeting(title="历史迁移测试", data_scope="synthetic"))
        mid = m["id"]
        wb1.utterance(owner1, mid, Utterance(segment_id="s1", text="历史迁移基准发言。"))
        q = wb1.question(owner1, mid, NewQuestion(title="历史大网页问题", public_query="legacy web payload"))
        wb1.control(owner1, mid, "end")
        snap = wb1.snapshot(owner1, mid)
        mdir = mig_meetings / snap["meeting"]["directory"]
        wb1.store.close()

        # Create 5 extra legacy index-*.md files and empty .zsjh-temporary.sqlite3
        extra_rel = []
        for idx in range(1, 6):
            rel = f"{snap['meeting']['directory']}/index-0000009{idx}.md"
            (mig_meetings / rel).write_text(f"# Old {idx}\n", encoding="utf-8")
            extra_rel.append(rel)
        latest_rel = f"{snap['meeting']['directory']}/index-00000999.md"
        (mig_meetings / latest_rel).write_text("# Latest\n", encoding="utf-8")

        empty_tmp = mig_meetings / ".zsjh-temporary.sqlite3"
        tconn = sqlite3.connect(empty_tmp)
        tconn.execute("CREATE TABLE temporary_files(path TEXT PRIMARY KEY)")
        tconn.commit()
        tconn.close()

        # Non-empty temporary registry in a separate directory must NOT be deleted
        busy_dir = mig_root / "busy_meetings"
        busy_dir.mkdir(parents=True)
        busy_tmp = busy_dir / ".zsjh-temporary.sqlite3"
        bconn = sqlite3.connect(busy_tmp)
        bconn.execute("CREATE TABLE temporary_files(path TEXT PRIMARY KEY)")
        bconn.execute("INSERT INTO temporary_files VALUES ('in-flight.tmp')")
        bconn.commit()
        bconn.close()
        self.assertFalse(wb1._cleanup_empty_legacy_temp_registry(busy_dir))
        self.assertTrue(busy_tmp.exists())

        # Downgrade DB to user_version=0, wb_schema=1, inject ghost tables & bloated payloads
        raw_conn = sqlite3.connect(mig_db)
        raw_conn.execute("PRAGMA user_version=0")
        raw_conn.execute("CREATE VIRTUAL TABLE wb_reference_fts USING fts5(content)")
        raw_conn.execute("CREATE TABLE wb_reference_chunks(id TEXT PRIMARY KEY, body TEXT)")
        raw_conn.execute(
            "UPDATE records SET data=? WHERE kind='wb_schema' AND id='version'",
            (encode({"version": 1}),),
        )
        q_row = json.loads(raw_conn.execute("SELECT data FROM records WHERE kind='wb_question' AND id=?", (q["id"],)).fetchone()[0])
        q_row["state"] = "completed"
        q_row["result"] = {
            "answer": "已核实结论",
            "evidence_status": "supported",
            "claims": [{"text": "结论", "source_id": "src-1", "quote": "关键引文保留"}],
            "sources": [{"id": "src-1", "url": "https://example.com/a", "title": "示例", "read_status": "read", "text": "网页正文" * 2000}],
        }
        raw_conn.execute("UPDATE records SET data=? WHERE kind='wb_question' AND id=?", (encode(q_row), q["id"]))
        raw_conn.execute(
            "INSERT INTO records VALUES ('wb_question_source_text', ?, ?)",
            (q["id"], encode({"meeting_id": mid, "question_id": q["id"], "texts": {"src-1": "冗余正文" * 1000}})),
        )
        m_row = json.loads(raw_conn.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()[0])
        m_row["index_path"] = latest_rel
        m_row["index_paths"] = [*extra_rel, latest_rel]
        m_row["summary"] = {
            "state": "completed",
            "fingerprint": "fp-1",
            "generation": 1,
            "result": {"overview": "历史内联纪要总结", "topics": [], "decisions": [], "actions": [], "open_questions": []},
        }
        raw_conn.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?", (encode(m_row), mid))
        raw_conn.commit()
        raw_conn.close()

        # Re-open Workbench -> Migration v2 must run cleanly and idempotently
        app2 = create_app(mig_db, {
            "TESTING": True,
            "WORKBENCH_ROOT": mig_meetings,
            "WORKBENCH_SETTINGS_PATH": mig_root / "providers.json",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True},
        })
        wb2 = app2.extensions["workbench"]
        self.addCleanup(wb2.store.close)
        owner2 = wb2.store.authenticate(members[0]["token"])

        with wb2.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_USER_VERSION)
            self.assertEqual(wb2.store._get(db, "wb_schema", "version")["version"], 2)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for ghost in GHOST_REFERENCE_TABLES:
                self.assertNotIn(ghost, tables)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_question_source_text'").fetchone()[0], 0)
            migrated_q = wb2.store._get(db, "wb_question", q["id"])
            self.assertNotIn("text", migrated_q["result"]["sources"][0])
            self.assertEqual(migrated_q["result"]["claims"][0]["quote"], "关键引文保留")
            raw_m = wb2.store._get(db, "wb_meeting", mid)
            self.assertNotIn("result", raw_m["summary"])
            self.assertTrue(raw_m["summary"]["has_result"])
            self.assertEqual(raw_m["index_paths"], [latest_rel])

        self.assertFalse(empty_tmp.exists())
        index_files = [p.name for p in mdir.iterdir() if p.name.startswith("index-")]
        self.assertEqual(index_files, ["index-00000999.md"])
        snap2 = wb2.snapshot(owner2, mid)
        self.assertEqual(snap2["meeting"]["summary"]["result"]["overview"], "历史内联纪要总结")

    def test_summary_cold_split_light_updates_hydration_and_index_pruning(self):
        m = self.wb.create(self.owner, NewMeeting(title="纪要冷热分离", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="确认切流阈值定在千分之五，由张工周三完成验收。"))
        # Trigger multiple index publications while active -> capped at <= 4 snapshots on disk
        for idx in range(6):
            self.wb.rename_meeting(self.owner, mid, f"纪要冷热分离-{idx}")
        active_snap = self.wb.snapshot(self.owner, mid)
        mdir = self.meetings_root / active_snap["meeting"]["directory"]
        active_index_files = sorted(p.name for p in mdir.iterdir() if p.name.startswith("index-"))
        self.assertLessEqual(len(active_index_files), 4)
        self.assertEqual(len(active_snap["meeting"]["index_paths"]), len(active_index_files))

        # End meeting -> index snapshots pruned to 1
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        seg = work["segments"][0]
        summary_payload = {
            "overview": "本场会议确认了切流阈值与周三验收安排。",
            "topics": [{"text": "确认切流阈值定在千分之五", "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}]}],
            "decisions": [{"text": "切流阈值定在千分之五", "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}]}],
            "actions": [{"text": "张工周三完成验收", "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}]}],
            "open_questions": [],
        }
        self.wb.finish_summary(self.agent, work, result=summary_payload)

        ended_index_files = [p.name for p in mdir.iterdir() if p.name.startswith("index-")]
        self.assertEqual(len(ended_index_files), 1)

        # Raw wb_meeting row is lightweight (no inline summary.result), cold row holds payload
        with self.store.read_transaction() as db:
            raw_m = self.store._get(db, "wb_meeting", mid)
            self.assertNotIn("result", raw_m["summary"])
            self.assertTrue(raw_m["summary"]["has_result"])
            cold_sum = self.store._get(db, "wb_meeting_summary", mid)
            self.assertEqual(cold_sum["result"]["overview"], summary_payload["overview"])

        # Light update (rename_meeting) must NOT wipe cold wb_meeting_summary
        self.wb.rename_meeting(self.owner, mid, "纪要冷热分离-终版")
        home_data = self.wb.home(self.owner)
        home_m = next(row for row in home_data["meetings"] if row["id"] == mid)
        self.assertNotIn("result", home_m["summary"])
        self.assertNotIn("result_hash", home_m["summary"])

        # Hydrated readers: snapshot, summary_revisions, feedback, and overview Ask evidence
        snap_done = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap_done["meeting"]["summary"]["result"]["overview"], summary_payload["overview"])
        self.assertEqual(len(snap_done["meeting"]["index_paths"]), 1)

        revs = self.wb.summary_revisions(self.owner, mid)
        self.assertTrue(revs["points"])

        fb = self.wb.memory_preferences.feedback(self.owner, mid, {"surface": "summary", "key": "detail", "value": "concise"})
        self.assertIsInstance(fb, dict)

        ev = MeetingAskEvidence(self.wb)
        excerpts = ev.select(self.owner, mid, "这场会主要讲了什么？")
        self.assertTrue(excerpts)

        # Delete meeting -> cascade-deletes wb_meeting_summary
        self.wb.delete_meeting(self.owner, mid, mid)
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_meeting_summary' AND id=?", (mid,)).fetchone()[0],
                0,
            )

    def test_deferred_fts_hot_put_and_lazy_ask_flush_plus_search_meeting_meta(self):
        m = self.wb.create(self.owner, NewMeeting(title="延迟索引与搜索校验", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="u1", text="基线版本 v0.2.3 灰度通过，星桥网关延迟稳定。"))

        # Hot utterance write leaves dirty=1 without synchronous double-write in _put
        with self.store.read_transaction() as db:
            dirty_rows = db.execute("SELECT id, dirty FROM wb_segment_fts_state WHERE id LIKE ?", (f"{mid}:%",)).fetchall()
        self.assertEqual(len(dirty_rows), 1)
        self.assertEqual(dirty_rows[0][1], 1)

        q = self.wb.question(self.owner, mid, NewQuestion(title="星桥网关 v0.2.3 压测指标", public_query="gateway v0.2.3"))
        search_res = self.wb.search_meeting(self.owner, mid, "v0.2.3")
        self.assertEqual(search_res["segment_total"], 1)
        self.assertEqual(search_res["question_total"], 1)
        self.assertEqual(search_res["questions"][0]["id"], q["id"])
        self.assertEqual(search_res["questions"][0]["version"], 1)

        # Live Ask Vera lazily flushes dirty FTS so recall matches linear scan immediately
        ev = MeetingAskEvidence(self.wb)
        hits, _ = ev.global_candidates(self.owner, "星桥网关延迟怎么样？")
        self.assertEqual([h["meeting_id"] for h in hits], [mid])
        with self.store.read_transaction() as db:
            dirty_after = db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1").fetchone()[0]
        self.assertEqual(dirty_after, 0)

    def test_budget_index_cached_legacy_diagnostics_and_ended_event_compaction(self):
        budget = ModelBudget(self.root / "model-usage.sqlite3", limit="unlimited")
        self.addCleanup(budget.close)
        with sqlite3.connect(budget.path) as bdb:
            indexes = {r[0] for r in bdb.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_requests_created", indexes)

        m = self.wb.create(self.owner, NewMeeting(title="事件压缩与诊断缓存", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="讨论海若算力集群双活验收。"))
        q = self.wb.question(self.owner, mid, NewQuestion(title="算力双活指标", public_query="cluster active-active"))
        self.wb.action(self.owner, q["id"], QuestionAction(action="approve", expected_version=1))
        work = self.wb.claim(self.agent)
        with patch("live.workbench.time.time", return_value=2000.0):
            self.wb.stage(self.agent, work, "synthesizing")
            rid = budget.reserve()
            budget.record(rid, {"state": "outcome_unknown", "error_kind": "ReadTimeout"})
        with patch("live.workbench.time.time", return_value=2045.5):
            self.wb.fail(self.agent, work, "outcome_unknown", details=None)
        # Inject >250 intervening requests and a later unrelated synthesizing event to prove
        # per-question windowed ledger lookup never truncates an early failed question.
        with sqlite3.connect(budget.path) as bdb:
            bdb.executemany(
                "INSERT INTO requests(created, usage) VALUES (?, ?)",
                [(2100.0 + idx, json.dumps({"state": "ok"})) for idx in range(260)],
            )
            bdb.commit()
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO events VALUES (?,?,?,?)",
                (mid, 4900, "later-synth", encode({"id": "ev-later", "seq": 4900, "type": "research.synthesizing", "received_at": 2500.0, "payload": {"question_id": "q-other"}})),
            )

        # Repeated snapshot() polls cache legacy failure lookup without mutating wb_question
        with patch("live.workbench.read_historical_ledger", wraps=read_historical_ledger) as spy:
            snap1 = self.wb.snapshot(self.owner, mid)
            snap2 = self.wb.snapshot(self.owner, mid)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(snap1["questions"][0]["error_details"]["provenance"], "historical_ledger")
            self.assertEqual(snap1["questions"][0]["error_details"], snap2["questions"][0]["error_details"])

        # End meeting and inject 80 old coordinator.processed/transcript.retracted events + 45 recent events
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            for i in range(1, 81):
                etype = "coordinator.processed" if i % 2 == 0 else "transcript.retracted"
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?)",
                    (mid, 5000 + i, f"old-op:{i}", encode({"id": f"e-{i}", "seq": 5000 + i, "type": etype, "payload": {"pad": "y" * 400}})),
                )
            for i in range(1, 46):
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?)",
                    (mid, 6000 + i, f"tail-ev:{i}", encode({"id": f"t-{i}", "seq": 6000 + i, "type": "question.mentioned", "payload": {"idx": i}})),
                )
        before_activity = self.wb.snapshot(self.owner, mid)["activity"]
        dry = compact_database(self.db_path, dry_run=True)
        self.assertGreaterEqual(dry["ended_operational_event_rows"], 80)

        res = compact_database(self.db_path, dry_run=False)
        self.assertGreaterEqual(res["deleted_ended_operational_rows"], 80)
        after_activity = self.wb.snapshot(self.owner, mid)["activity"]
        self.assertEqual(after_activity, before_activity)

    def test_compact_database_refuses_higher_user_version_and_respects_schema_lock(self):
        schema_lock = FileLock(str(self.db_path) + ".schema.lock")
        with schema_lock:
            with self.assertRaises(SystemExit):
                compact_database(self.db_path, dry_run=True)
            with self.assertRaises(SystemExit):
                compact_database(self.db_path, dry_run=False)

        future_dir = self.root / "future_state"
        future_dir.mkdir(mode=0o700)
        future_db = future_dir / "state.sqlite3"
        conn = sqlite3.connect(future_db)
        conn.execute("CREATE TABLE records(kind TEXT, id TEXT, data TEXT, PRIMARY KEY(kind, id))")
        conn.execute("CREATE TABLE events(meeting TEXT, seq INTEGER, key TEXT, data TEXT)")
        conn.execute("CREATE TABLE wb_future_v3_feature(id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE wb_reference_chunks(id TEXT PRIMARY KEY)")
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()
        future_db.chmod(0o600)

        for dry in (True, False):
            with self.assertRaises(SystemExit):
                compact_database(future_db, dry_run=dry)

        verify = sqlite3.connect(future_db)
        try:
            self.assertEqual(verify.execute("PRAGMA user_version").fetchone()[0], 3)
            tables = {r[0] for r in verify.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("wb_future_v3_feature", tables)
            self.assertIn("wb_reference_chunks", tables)
        finally:
            verify.close()


if __name__ == "__main__":
    unittest.main()
