"""50WH R6 verification suite: Python Core Runtime & Transport (9 low-risk wins).

Covers all 9 optimizations and all 4 harsh conditions:
  1. Huge account (500 meetings / 105k segments / 40k passages / 50k seg_ref rows)
  2. Slow network / external latency (500ms DashScope POST, 300ms rmtree, TLS reuse
     across ephemeral threads + 40ms WAN RTT, huge LF-only & mixed SSE chunks)
  3. Constrained device / SQLite 3.45 compat (PRAGMA cache_size=-256, never hardcoding
     USING COVERING INDEX, bounded home JSON bytes cache <= 16, bounded LIFO session pool)
  4. Mid-flight failure / tamper / rollback / cancellation (DashScope failure/meeting-ended/
     revoked/revision-drift/race, synchronous passage tamper + MinutesFence, rmtree failure
     -> delete_failed, ModelSessions.retire() idle/in-flight lifecycle)

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import http.server
from tests.loopback_http import LoopbackThreadingHTTPServer
import json
import os
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from flask import Flask

from live.business_memory import BusinessMemory
from live.meeting_references import (
    MeetingReferences,
    _passage_meta_stats_match,
    _passage_meta_synced,
)
from live.minutes_restore import check_current, install as install_minutes_fence
from live.minutes_service import init as init_minutes_tables
from live.model_budget import ModelBudget
from live.model_stream import read_completion
from live.model_transport import ModelSessions
from live.provider_settings import ModelService
from live.search_providers import KeepAliveHTTPAdapter
from live.speech_settings import DashScopeVocabularySync, TEST_SAMPLE_VERSION
from live.store import LiveError, LiveStore
from live.workbench import Workbench
from live.workbench_contracts import (
    NewMeeting,
    SpeechAuthorization,
    SpeechSessionRequest,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from live_api import create_app


class Test50WHR6WriteLockBootTransport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r6-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def _make_speech_app(self, name: str, hotwords=("星桥网关", "海若模型")):
        db_path = self.root / f"{name}.sqlite3"
        settings_path = self.root / f"{name}-providers.json"
        verified = {
            "text": "语音转写，完整识别",
            "duration_ms": 1200,
            "tested_at": 1.0,
            "sample_version": TEST_SAMPLE_VERSION,
        }
        settings_path.write_text(json.dumps({
            "revision": 1,
            "model": {},
            "search": {},
            "speech": {
                "live_provider": "dashscope",
                "file_provider": "deepseek",
                "custom_hotwords": list(hotwords),
                "providers": {
                    "dashscope": {
                        "base_url": "https://dashscope.aliyuncs.com",
                        "api_key": "fixture-dashscope-key",
                    },
                    "deepseek": {"api_key": "fixture-deepseek-key"},
                },
                "verification": {
                    "dashscope": {"live": verified, "file": verified},
                    "deepseek": {"file": verified},
                },
            },
        }))
        with patch.dict(os.environ, {}, clear=True):
            app = create_app(db_path, {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / f"{name}-meetings",
                "WORKBENCH_SETTINGS_PATH": settings_path,
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
                "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
            })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        seed = wb.store.seed(fixture=True)
        owner = wb.store.authenticate(seed["members"][0]["token"])
        agent = wb.store.authenticate(seed["members"][-1]["token"])
        client = app.test_client()
        agent_headers = {
            "Authorization": "Bearer " + seed["members"][-1]["token"],
            "X-ZSJH-Speech-Token": "fixture-speech-token",
        }
        return app, wb, owner, agent, client, agent_headers

    def _start_dashscope_meeting(self, wb, owner, client, agent_headers, epoch="ep-1"):
        rev = wb.provider_settings.current.revision
        meeting = wb.create(owner, NewMeeting(title="合成语音会议", data_scope="real"))
        mid = meeting["id"]
        wb.speech_authorize(owner, mid, SpeechAuthorization(
            provider="dashscope", kind="live", sources=["system"], revision=rev,
        ))
        resp = client.post(
            f"/internal/live/v2/meetings/{mid}/recordings",
            headers=agent_headers,
            json={
                "provider": "dashscope",
                "recording_id": epoch,
                "sources": ["system"],
                "settings_revision": rev,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        return mid

    # ------------------------------------------------------------------
    # Win 1: speech_session moves blocking DashScope HTTP outside SQLite lock
    # ------------------------------------------------------------------
    def test_1_speech_session_slow_http_no_writelock_and_midflight_failures(self):
        _app, wb, owner, agent, client, agent_headers = self._make_speech_app("speech-slow")
        mid = self._start_dashscope_meeting(wb, owner, client, agent_headers, epoch="ep-slow")

        # (a) 500ms slow DashScope HTTPS POST does NOT block concurrent SQLite writers
        in_http = threading.Event()

        def finish_during_http(worker, operation):
            # A worker's own TimeoutError must not be mistaken for a wait timeout.
            try:
                worker.exception(timeout=5.0)
            except TimeoutError:
                self.fail(f"{operation} did not finish within 5s during speech HTTP")
            worker.result()

        def slow_sync(self_sync, base_url, api_key, model, terms):
            in_http.set()
            finish_during_http(writer, "Concurrent writer")
            # A separate reader must see the committed probe before HTTP returns.
            with wb.store.read_transaction() as db:
                self.assertEqual(wb.store._get(db, "wb_r6_probe", "concurrent"), {"ok": True})
            time.sleep(0.5)
            return "vocab-r6-ok"

        def concurrent_writer():
            self.assertTrue(in_http.wait(timeout=3.0), "Writer never observed speech HTTP start")
            t0 = time.perf_counter()
            with wb.store.transaction() as db:
                acquired = time.perf_counter()
                wb.store._put(db, "wb_r6_probe", "concurrent", {"ok": True})
                written = time.perf_counter()
            return t0, acquired, written, time.perf_counter()

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(concurrent_writer)
            with patch.object(DashScopeVocabularySync, "sync", slow_sync):
                res = wb.speech_session(
                    agent, mid, SpeechSessionRequest(task_id="ep-slow", kind="live", sources=["system"]),
                    renew=False,
                )
        self.assertEqual(res.get("vocabulary_id"), "vocab-r6-ok")
        t0, acquired, written, committed = writer.result()
        self.assertLess(
            (committed - t0) * 1000.0, 100.0,
            f"Speech HTTP concurrent write: checkout/lock {(acquired - t0) * 1000:.1f}ms, "
            f"put {(written - acquired) * 1000:.1f}ms, commit/release {(committed - written) * 1000:.1f}ms",
        )

        # (b) Lazy init lock + clean shutdown close
        sync_obj = wb._vocab_sync
        self.assertIsInstance(sync_obj, DashScopeVocabularySync)
        with sync_obj._sessions.acquire():
            pass
        self.assertEqual(len(sync_obj._sessions.sessions), 1)
        wb.close_vocab_sync()
        self.assertIsNone(wb._vocab_sync)
        self.assertEqual(len(sync_obj._sessions.sessions), 0)

        # Thread-safe concurrent lazy init returns single DashScopeVocabularySync instance
        with ThreadPoolExecutor(max_workers=6) as pool:
            instances = list(pool.map(lambda _: wb._get_vocab_sync(), range(12)))
        self.assertEqual(len({id(x) for x in instances}), 1)

        # (c) Mid-flight failure matrix: meeting ended / auth revoked / settings changed / duplicate claim / HTTP error
        for scenario in ("ended", "revoked", "settings_changed", "already_claimed", "http_error"):
            with self.subTest(scenario=scenario):
                s_mid = self._start_dashscope_meeting(wb, owner, client, agent_headers, epoch=f"ep-{scenario}")
                entered = threading.Event()

                def mutate_midflight():
                    self.assertTrue(entered.wait(timeout=3.0), f"{scenario}: speech HTTP never started")
                    if scenario == "ended":
                        with wb.store.transaction() as db:
                            m = wb.store._get(db, "wb_meeting", s_mid)
                            m["state"] = "ended"
                            wb._save(db, m)
                    elif scenario == "revoked":
                        wb.speech_authorize(owner, s_mid, SpeechAuthorization(revoke=True))
                    elif scenario == "settings_changed":
                        cur = wb.provider_settings.current
                        speech = cur.speech.model_copy(
                            update={"custom_hotwords": (*cur.speech.custom_hotwords, "在途热词变更")}
                        )
                        wb.provider_settings.commit(
                            cur.model_copy(update={"revision": cur.revision + 1, "speech": speech})
                        )
                    elif scenario == "already_claimed":
                        with wb.store.transaction() as db:
                            m = wb.store._get(db, "wb_meeting", s_mid)
                            lease = time.time() + 30
                            m["capture_epochs"][f"ep-{scenario}"]["lease_until"] = lease
                            wb._save(db, m)
                        return lease

                def hooked_sync(_self_sync, *_args):
                    entered.set()
                    finish_during_http(mutation, scenario)
                    if scenario == "http_error":
                        raise RuntimeError("synthetic DashScope timeout")
                    return "vocab-late"

                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(DashScopeVocabularySync, "sync", hooked_sync):
                    mutation = pool.submit(mutate_midflight)
                    req = SpeechSessionRequest(task_id=f"ep-{scenario}", kind="live", sources=["system"])
                    if scenario == "http_error":
                        with self.assertRaisesRegex(RuntimeError, "synthetic DashScope timeout"):
                            wb.speech_session(agent, s_mid, req, renew=False)
                    else:
                        with self.assertRaises(LiveError) as caught:
                            wb.speech_session(agent, s_mid, req, renew=False)
                        self.assertEqual(caught.exception.status, 409)
                # A worker failure cannot satisfy an expected speech_session exception.
                competing_lease = mutation.result()

                # A rejected session must leave the competing claim intact.
                with wb.store.read_transaction() as db:
                    m_after = wb.store._get(db, "wb_meeting", s_mid)
                    ep = m_after["capture_epochs"][f"ep-{scenario}"]
                    if scenario == "already_claimed":
                        self.assertEqual(ep.get("lease_until"), competing_lease)
                    else:
                        self.assertNotIn("lease_until", ep)

    def test_speech_claim_never_sends_another_accounts_terms_after_preflight(self):
        _, wb, owner, agent, client, headers = self._make_speech_app("speech-account")
        mid = self._start_dashscope_meeting(wb, owner, client, headers)
        request = SpeechSessionRequest(task_id="ep-1", kind="live", sources=["system"])
        validate = wb._validate_speech_session

        def rotate_after_validation(*args, **kwargs):
            validated = validate(*args, **kwargs)
            settings = validated[-1]
            speech = settings.speech
            replacement = speech.providers.dashscope.model_copy(update={"api_key": "fixture-second-account"})
            wb.provider_settings.commit(settings.model_copy(update={
                "revision": settings.revision + 1,
                "speech": speech.model_copy(update={
                    "custom_hotwords": ("第二账户合成词",),
                    "providers": speech.providers.model_copy(update={"dashscope": replacement}),
                }),
            }))
            return validated

        with patch.object(wb, "_validate_speech_session", side_effect=rotate_after_validation), \
                patch.object(DashScopeVocabularySync, "sync", return_value="unexpected") as sync:
            with self.assertRaises(LiveError) as caught:
                wb.speech_session(agent, mid, request, renew=False)
            self.assertEqual(caught.exception.status, 409)
            sync.assert_not_called()
        with wb.store.read_transaction() as db:
            self.assertNotIn("lease_until", wb.store._get(db, "wb_meeting", mid)["capture_epochs"]["ep-1"])

    # ------------------------------------------------------------------
    # Win 2: _passage_meta_synced fast path on meeting_id + cold boot seeding + single pass
    # ------------------------------------------------------------------
    def test_2_passage_meta_cold_boot_seeding_40k_and_tamper_detection(self):
        refs_state = self.root / "state-refs-40k"
        refs_state.mkdir(parents=True, exist_ok=True)
        db_path = refs_state / "refs_40k.sqlite3"
        store = LiveStore(db_path)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = Workbench(store, self.root / "refs_meetings")
        mids = [wb.create(owner, NewMeeting(title=f"资料会{i}", data_scope="synthetic"))["id"] for i in range(4)]
        target_mid = mids[0]

        # Seed 40,000 passages (10,000 per meeting)
        with store.transaction() as db:
            rid = 0
            for mi, mid in enumerate(mids):
                for di in range(2):
                    did = f"local-doc-{mi}-{di}"
                    db.execute(
                        "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                        (did, mid, f"doc_{di}.md", 5000, 1000.0 + di, ""),
                    )
                    rows = [
                        (rid + k + 1, mid, did, f"c-{k:04d}", k, f"第{k}节", f"合成参考段落 {mi}-{di}-{k}")
                        for k in range(5000)
                    ]
                    rid += 5000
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
        store.close()

        # Cold restart under constrained PRAGMA cache_size=-256
        store2 = LiveStore(db_path)
        self.addCleanup(store2.close)
        wb2 = Workbench(store2, self.root / "refs_meetings")
        with store2.read_transaction(fenced=True) as db:
            db.execute("PRAGMA cache_size=-256")
            with patch("live.meeting_references._passage_meta_stats_match", wraps=_passage_meta_stats_match) as spy:
                t0 = time.perf_counter()
                self.assertTrue(_passage_meta_synced(db, meeting_id=target_mid))
                self.assertTrue(_passage_meta_synced(db))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                spy.assert_not_called()
            self.assertLess(elapsed_ms, 20.0)

        # Install MinutesFence on the same DB and verify cold restart preserves fast path & tamper detection
        app = Flask("r6-fence")
        app.config["TESTING"] = True
        app.config["WORKBENCH_MINUTES_AUTHORITY_ROOT"] = self.root / "r6-authority"
        app.config["WORKBENCH_MINUTES_BACKUP_ROOT"] = db_path.parent
        install_minutes_fence(app, wb2, init_minutes_tables)
        with store2.read_transaction(fenced=True) as db:
            check_current(store2, db)
            self.assertTrue(_passage_meta_synced(db, meeting_id=target_mid))

        # Synchronous tamper via external sqlite3.connect (same rowids, same count, dirty=0)
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute(
                "UPDATE wb_local_passage_content SET c5='篡改后的内容' WHERE id=1"
            )
            ext.commit()
        finally:
            ext.close()
        with store2.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db, meeting_id=target_mid))
            self.assertFalse(_passage_meta_synced(db))
            self.assertFalse(_passage_meta_stats_match(db))

        # Single-pass _passage_meta_stats_match also catches extra row in meta (|meta| > |passages|)
        db_extra = self.root / "refs_extra.sqlite3"
        s_extra = LiveStore(db_extra)
        self.addCleanup(s_extra.close)
        wb_extra = Workbench(s_extra, self.root / "refs_extra_m")
        seed_e = s_extra.seed(fixture=True)
        owner_e = s_extra.authenticate(seed_e["members"][0]["token"])
        me = wb_extra.create(owner_e, NewMeeting(title="额外行检测", data_scope="synthetic"))
        wb_extra.local_materials.attach(owner_e, me["id"], "a.md", "# 节\n正文内容\n".encode("utf-8"))
        # Live attach should keep receipt warm so immediate materials check skips rescan
        with s_extra.read_transaction(fenced=True) as db:
            with patch("live.meeting_references._passage_meta_stats_match", wraps=_passage_meta_stats_match) as spy:
                self.assertTrue(_passage_meta_synced(db, meeting_id=me["id"]))
                spy.assert_not_called()
        with s_extra.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_passage_meta VALUES(999, ?, 'ghost', 'c-9', 9, '第9节', '幽灵行')",
                (me["id"],),
            )
        with s_extra.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_stats_match(db))
            self.assertFalse(_passage_meta_synced(db))

    # ------------------------------------------------------------------
    # Win 3: idx_bm_seg_ref_eid on wb_business_memory_seg_ref(entry_id)
    # ------------------------------------------------------------------
    def test_3_business_memory_seg_ref_entry_id_index_50k_rows(self):
        db_path = self.root / "bm_50k.sqlite3"
        store = LiveStore(db_path)
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        wb = Workbench(store, self.root / "bm_meetings")
        bm = wb.business_memory
        proj = seed["project_id"]

        with store.transaction() as db:
            rows = [(proj, f"m-{i // 100}", f"s-{i % 100}", f"ent-{i % 5000}") for i in range(50_000)]
            db.executemany("INSERT OR IGNORE INTO wb_business_memory_seg_ref VALUES(?,?,?,?)", rows)

        with store.transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            plan = " | ".join(
                str(r[3]) for r in db.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM wb_business_memory_seg_ref WHERE entry_id=?",
                    ("ent-42",),
                )
            )
            self.assertIn("idx_bm_seg_ref_eid", plan)
            self.assertNotIn("SCAN wb_business_memory_seg_ref", plan)

            for k in range(25):
                db.execute("INSERT OR IGNORE INTO wb_business_memory_seg_ref_dirty VALUES(?)", (f"ent-{k}",))
            t0 = time.perf_counter()
            bm._sync_dirty_seg_refs(db)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(dt_ms, 50.0)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref WHERE entry_id='ent-0'").fetchone()[0],
                0,
            )

    # ------------------------------------------------------------------
    # Win 4: Fast LiveStore.__init__ cold boot (105k segments, sparse nonfinal idx, drift checks)
    # ------------------------------------------------------------------
    def test_4_store_cold_boot_105k_segments_null_parity_and_drift_repair(self):
        db_path = self.root / "boot_105k.sqlite3"
        store = LiveStore(db_path)
        proj = store.seed(fixture=True)["project_id"]
        with store.transaction() as db:
            m_rows = [
                ("wb_meeting", f"wb-m-{mi:04d}", json.dumps({
                    "id": f"wb-m-{mi:04d}", "project_id": proj, "title": f"会议{mi}",
                    "state": "ended", "created_at": 1700000000.0 + mi, "generation": 1,
                }))
                for mi in range(500)
            ]
            db.executemany("INSERT INTO records VALUES(?,?,?)", m_rows)
            seg_rows = []
            fts_rows = []
            for i in range(105_000):
                mid = f"wb-m-{i % 500:04d}"
                key = f"{mid}:s-{i:06d}"
                if i < 50:
                    stype = "transcript.retracted"
                    doc = {"segment_id": f"s-{i:06d}", "meeting_id": mid, "event_seq": i, "type": stype, "text": "撤回"}
                elif i < 80:
                    stype = "transcript.interim"
                    doc = {"segment_id": f"s-{i:06d}", "meeting_id": mid, "event_seq": i, "type": stype, "text": "草稿"}
                elif i < 100:
                    stype = None
                    doc = {"segment_id": f"s-{i:06d}", "meeting_id": mid, "event_seq": i, "text": "无类型旧数据"}
                else:
                    stype = "transcript.final"
                    doc = {"segment_id": f"s-{i:06d}", "meeting_id": mid, "event_seq": i, "type": stype, "text": "合成定稿"}
                    fts_rows.append((key, 0))
                seg_rows.append(("wb_segment", key, json.dumps(doc)))
                if len(seg_rows) >= 5000:
                    db.executemany("INSERT INTO records VALUES(?,?,?)", seg_rows)
                    seg_rows.clear()
            if seg_rows:
                db.executemany("INSERT INTO records VALUES(?,?,?)", seg_rows)
            db.execute("DELETE FROM wb_segment_fts_state")
            db.executemany("INSERT INTO wb_segment_fts_state(id, dirty) VALUES(?,?)", fts_rows)
        store.close()

        # Re-open: verify sparse partial index, exact NULL parity, and pooled writer reuse
        t0 = time.perf_counter()
        reopened = LiveStore(db_path)
        boot_ms = (time.perf_counter() - t0) * 1000.0
        self.addCleanup(reopened.close)
        self.assertLess(boot_ms, 250.0)
        self.assertEqual(len(reopened._write_pool), 1)

        with reopened.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            plan = " | ".join(
                str(r[3]) for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM wb_segment_meta WHERE type IS NOT 'transcript.final'"
                )
            )
            self.assertIn("idx_wb_seg_meta_nonfinal", plan)
            total = db.execute("SELECT COUNT(*) FROM wb_segment_meta").fetchone()[0]
            non_final = db.execute(
                "SELECT COUNT(*) FROM wb_segment_meta WHERE type IS NOT 'transcript.final'"
            ).fetchone()[0]
            exact_final = db.execute(
                "SELECT COUNT(*) FROM wb_segment_meta WHERE type='transcript.final'"
            ).fetchone()[0]
            fts_cnt = db.execute("SELECT COUNT(*) FROM wb_segment_fts_state").fetchone()[0]
            self.assertEqual(total, 105_000)
            self.assertEqual(non_final, 100)
            self.assertEqual(total - non_final, exact_final)
            self.assertEqual(exact_final, 104_900)
            self.assertEqual(fts_cnt, 104_900)
        reopened.close()

        # Schema-drift detection MUST still repair modified legacy index definitions even when all names exist!
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute("DROP INDEX idx_wb_seg_stream_audio_end")
            ext.execute(
                "CREATE INDEX idx_wb_seg_stream_audio_end ON records(kind, json_extract(data,'$.meeting_id'))"
            )
            ext.execute("DROP INDEX idx_wb_ask_turn_single_mid")
            ext.execute(
                "CREATE INDEX idx_wb_ask_turn_single_mid ON records(json_extract(data,'$.project'), id)"
            )
            ext.commit()
        finally:
            ext.close()

        healed = LiveStore(db_path)
        self.addCleanup(healed.close)
        with healed.read_transaction(fenced=True) as db:
            cols = db.execute("PRAGMA index_info(idx_wb_seg_stream_audio_end)").fetchall()
            self.assertEqual(len(cols), 8)
            self.assertEqual(cols[-1][2], "id")
            ask_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_wb_ask_turn_single_mid'"
            ).fetchone()[0]
            self.assertIn("source_meeting_ids[0]", ask_sql)

    # ------------------------------------------------------------------
    # Schema setup precedes the first pool checkout, normal opens must not create.
    # ------------------------------------------------------------------
    def test_only_initialization_can_create_the_database(self):
        for role in ("reader", "writer", "probe"):
            with self.subTest(role=role):
                path = self.root / f"{role} 会议 ?#.sqlite3"
                store = LiveStore(path)
                self.addCleanup(store.close)
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                store.close()  # Force a fresh handle, not a checkout of a pooled one.
                identity = store._database_file_id

                def move_after_stat():
                    previous = identity()
                    saved = path.with_suffix(".saved")
                    if not saved.exists():
                        path.rename(saved)
                    return previous

                with patch.object(store, "_database_file_id", side_effect=move_after_stat):
                    if role == "probe":
                        self.assertIsNone(store._read_probe_data_version())
                    else:
                        with self.assertRaises(sqlite3.OperationalError):
                            with (store.transaction() if role == "writer" else store.read_transaction()):
                                self.fail("opened a missing database")
                self.assertFalse(path.exists(), "a normal connection recreated the database")

    # Win 5: delete_meeting moves clean_temporaries + shutil.rmtree out of write lock
    def test_5_delete_meeting_rmtree_outside_writelock_and_error_recovery(self):
        db_path = self.root / "delete_lock.sqlite3"
        store = LiveStore(db_path)
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        wb = Workbench(store, self.root / "del_meetings")

        # (a) Slow rmtree (300ms) does NOT stall concurrent SQLite writers
        m1 = wb.create(owner, NewMeeting(title="删除并发测试", data_scope="synthetic"))
        wb.control(owner, m1["id"], "end")
        mdir1 = Path(m1["output_root"]) / m1["directory"]
        mdir1.mkdir(parents=True, exist_ok=True)
        (mdir1 / "artifact.txt").write_text("synthetic", encoding="utf-8")

        in_rmtree = threading.Event()
        orig_rmtree = shutil.rmtree
        trigger_sql = "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='trg_wb_seg_meta_del_v5'"

        def slow_rmtree(path, *args, **kwargs):
            in_rmtree.set()
            try:
                writer.result(timeout=5.0)
            except TimeoutError:
                self.fail("Concurrent writer could not finish while rmtree was in progress")
            # An independent reader must see both commits before the purge can repair the trigger.
            with store.read_transaction() as db:
                self.assertEqual(store._get(db, "wb_meeting", m1["id"])["state"], "deleting")
                self.assertEqual(store._get(db, "wb_r6_probe", "del_ping"), {"ok": True})
                self.assertIsNone(db.execute(trigger_sql).fetchone())
            time.sleep(0.3)
            return orig_rmtree(path, *args, **kwargs)

        def concurrent_writer():
            self.assertTrue(in_rmtree.wait(timeout=3.0))
            t0 = time.perf_counter()
            with store.transaction() as db:
                acquired = time.perf_counter()
                store._put(db, "wb_r6_probe", "del_ping", {"ok": True})
                written = time.perf_counter()
            committed = time.perf_counter()
            # The 100ms budget includes checkout, lock acquisition, write and commit.
            # Inject schema drift in a separate transaction in the same file-cleanup window.
            with store.transaction() as db:
                db.execute("DROP TRIGGER trg_wb_seg_meta_del_v5")
            return t0, acquired, written, committed

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(concurrent_writer)
            with patch("live.workbench.shutil.rmtree", side_effect=slow_rmtree) as remove:
                res = wb.delete_meeting(owner, m1["id"], m1["id"])
        remove.assert_called_once_with(mdir1)
        self.assertTrue(res["deleted"])
        t0, acquired, written, committed = writer.result()
        self.assertLess(
            (committed - t0) * 1000.0, 100.0,
            f"rmtree concurrent write: checkout/lock {(acquired - t0) * 1000:.1f}ms, "
            f"put {(written - acquired) * 1000:.1f}ms, commit/release {(committed - written) * 1000:.1f}ms",
        )
        self.assertFalse(mdir1.exists())
        with store.read_transaction() as db:
            definition = db.execute(trigger_sql).fetchone()
            self.assertIsNotNone(definition)
            self.assertEqual(definition[0], store.WB_META_DELETE_TRIGGERS["trg_wb_seg_meta_del_v5"])

        # (b) Mid-flight rmtree PermissionError cleanly records delete_failed in Tx #2
        m2 = wb.create(owner, NewMeeting(title="删除失败恢复测试", data_scope="synthetic"))
        wb.control(owner, m2["id"], "end")
        mdir2 = Path(m2["output_root"]) / m2["directory"]
        mdir2.mkdir(parents=True, exist_ok=True)
        (mdir2 / "locked.txt").write_text("synthetic", encoding="utf-8")

        with patch("live.workbench.shutil.rmtree", side_effect=PermissionError("synthetic denied")):
            with self.assertRaises(LiveError) as caught:
                wb.delete_meeting(owner, m2["id"], m2["id"])
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.details.get("deletion_state"), "delete_failed")
        with store.read_transaction() as db:
            m2_row = store._get(db, "wb_meeting", m2["id"])
            self.assertEqual(m2_row["state"], "delete_failed")
            self.assertIn("权限", m2_row["deletion_error"])
        # Retry succeeds cleanly once permission issue clears
        self.assertTrue(wb.delete_meeting(owner, m2["id"], m2["id"])["deleted"])

    # ------------------------------------------------------------------
    # Win 6: _recipient_for(readonly=True) uses pooled read_transaction + bounded busy_timeout
    # ------------------------------------------------------------------
    def test_6_recipient_for_readonly_uses_pooled_read_and_restores_busy_timeout(self):
        db_path = self.root / "recip_ro.sqlite3"
        app = create_app(db_path, {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "recip_meetings",
            "WORKBENCH_SETTINGS_PATH": self.root / "recip_settings.json",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        cur = wb.provider_settings.current
        updated = cur.model_copy(update={
            "revision": cur.revision + 1,
            "model": cur.model.model_copy(update={
                "enabled": True,
                "provider": "openai_compatible",
                "base_url": "http://127.0.0.1:9/v1",
                "name": "synth-model",
                "api_key": "fixture-model-key",
            }),
        })
        wb.provider_settings.commit(updated)
        wb.meeting_ask.sync_recipient()
        expected = wb.meeting_ask.current_recipient()["recipient_id"]
        rt = WorkbenchRuntime(wb)
        self.addCleanup(rt.close)
        stub = SimpleNamespace(config=updated.model)

        # Warm the read pool once, then verify pooled read_transaction reuse (same connection, zero new connects)
        self.assertEqual(rt._recipient_for(stub, readonly=True), expected)
        self.assertEqual(len(wb.store._unfenced_read_pool), 1)
        pooled_conn = wb.store._unfenced_read_pool[0]
        read_tx_calls = 0
        orig_read_tx = wb.store.read_transaction

        def spy_read_tx(*args, **kwargs):
            nonlocal read_tx_calls
            read_tx_calls += 1
            return orig_read_tx(*args, **kwargs)

        with patch.object(wb.store, "read_transaction", side_effect=spy_read_tx):
            for _ in range(20):
                self.assertEqual(rt._recipient_for(stub, readonly=True), expected)
        self.assertEqual(read_tx_calls, 20)
        self.assertEqual(len(wb.store._unfenced_read_pool), 1)
        self.assertIs(wb.store._unfenced_read_pool[0], pooled_conn)

        # Verify pooled reader busy_timeout was restored cleanly (not left stuck at 8ms!)
        with wb.store.read_transaction() as db:
            restored_timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertGreaterEqual(restored_timeout, 1000)

        # Verify non-blocking contention behavior: when DB has an exclusive lock from another connection,
        # _recipient_for(readonly=True) fails fast (~8ms) rather than stalling for 10,000ms!
        ext_lock = sqlite3.connect(str(db_path), isolation_level=None, timeout=1)
        try:
            ext_lock.execute("BEGIN EXCLUSIVE")
            t0 = time.perf_counter()
            try:
                rt._recipient_for(stub, readonly=True)
            except sqlite3.OperationalError:
                pass
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(dt_ms, 500.0, f"Contended readonly lookup stalled {dt_ms:.1f}ms")
        finally:
            try:
                ext_lock.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            ext_lock.close()

    # ------------------------------------------------------------------
    # Win 7: GET /live/v2/home warm 200 UTF-8 JSON bytes LRU cache
    # ------------------------------------------------------------------
    def test_7_home_warm_200_json_bytes_cache_headers_isolation_and_bounds(self):
        db_path = self.root / "home_cache.sqlite3"
        app = create_app(db_path, {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "home_meetings",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        seed = wb.store.seed(fixture=True)
        owner_token = seed["members"][0]["token"]
        member_token = seed["members"][1]["token"]
        owner = wb.store.authenticate(owner_token)
        owner_h = {"Authorization": f"Bearer {owner_token}"}
        member_h = {"Authorization": f"Bearer {member_token}"}

        wb.create(owner, NewMeeting(title="首页缓存会议甲", data_scope="synthetic"))
        client = app.test_client()

        # Warm miss -> populates bytes cache
        r1 = client.get("/live/v2/home", headers=owner_h)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.mimetype, "application/json")
        etag1 = r1.headers.get("ETag")
        self.assertTrue(etag1)

        # Warm hit -> bypasses wb.home() completely and returns identical bytes & ETag!
        with patch.object(wb, "home", side_effect=AssertionError("should hit bytes cache")):
            r2 = client.get("/live/v2/home", headers=owner_h)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_data(), r1.get_data())
            self.assertEqual(r2.headers.get("ETag"), etag1)
            self.assertEqual(r2.mimetype, "application/json")

            # 304 If-None-Match still returns 304 + Cache-Control: no-store
            r304 = client.get("/live/v2/home", headers={**owner_h, "If-None-Match": etag1})
            self.assertEqual(r304.status_code, 304)
            self.assertEqual(r304.headers.get("Cache-Control"), "no-store")

        # Role isolation: member gets distinct payload (no owner-only capabilities)
        rm = client.get("/live/v2/home", headers=member_h)
        self.assertEqual(rm.status_code, 200)
        self.assertNotEqual(rm.get_data(), r1.get_data())
        self.assertEqual(rm.get_json()["member"]["role"], "member")

        # wb.home() still returns an independent mutable cloned dict for Python callers
        d1 = wb.home(owner)
        d1["meetings"].append({"id": "mutated-local"})
        d2 = wb.home(owner)
        self.assertEqual(len(d2["meetings"]), 1)

        # External SQLite write invalidates bytes cache immediately
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute(
                "INSERT INTO records VALUES('wb_meeting', 'wb-ext-home', ?)",
                (json.dumps({
                    "id": "wb-ext-home", "project_id": seed["project_id"], "title": "外部写入新会议",
                    "state": "ended", "mode": "work", "data_scope": "synthetic",
                    "created_at": time.time() + 10, "generation": 1,
                    "coordinator_state": "idle", "recordings": [], "base_files": {},
                }),),
            )
            ext.commit()
        finally:
            ext.close()
        r_after_ext = client.get("/live/v2/home", headers=owner_h)
        self.assertEqual(r_after_ext.status_code, 200)
        self.assertIn("wb-ext-home", [m["id"] for m in r_after_ext.get_json()["meetings"]])

        # Capability mutation invalidates key immediately, and LRU cache remains bounded <= 16
        for idx in range(25):
            wb.capabilities["settings_revision"] = idx + 100
            r_cap = client.get("/live/v2/home", headers=owner_h)
            self.assertEqual(r_cap.status_code, 200)
            self.assertEqual(r_cap.get_json()["capabilities"]["settings_revision"], idx + 100)

        # Inspect closure cache size to prove <= 16 hard bound
        view_fn = app.view_functions["workbench_home"]
        cache_objs = [
            cell.cell_contents
            for cell in (view_fn.__closure__ or ())
            if isinstance(cell.cell_contents, dict) and any(isinstance(k, tuple) for k in cell.cell_contents)
        ]
        self.assertTrue(cache_objs)
        self.assertLessEqual(len(cache_objs[0]), 16)

    # ------------------------------------------------------------------
    # Win 8: O(N) SSE line parser on LF-only + mixed CR/CRLF/split chunks
    # ------------------------------------------------------------------
    def test_8_sse_lf_only_linear_time_and_whatwg_terminator_parity(self):
        # (a) Huge LF-only single chunk (3,000 lines, ZERO \r bytes)
        lf_lines = [
            f'data: {{"choices":[{{"delta":{{"content":"a"}}}}]}}\n\n'.encode()
            for _ in range(3000)
        ]
        lf_lines.append(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        big_lf = b"".join(lf_lines)

        class _ChunkResp:
            headers = {"Content-Type": "text/event-stream"}
            raw = None

            def __init__(self, chunks):
                self._chunks = chunks

            def iter_content(self, chunk_size=None):
                yield from self._chunks

        t0 = time.perf_counter()
        res_lf = read_completion(_ChunkResp([big_lf]), lambda _n: None)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(res_lf["choices"][0]["message"]["content"]), 3000)
        self.assertLess(dt_ms, 100.0, f"LF-only SSE parsing too slow ({dt_ms:.1f}ms)")

        # (b) Mixed LF, CRLF, lone CR, and CRLF split right across chunk boundaries (WHATWG §9.2.6)
        mixed_chunks = [
            b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"B"}}]}\r',
            b'\n\r\ndata: {"choices":[{"delta":{"content":"C"}}]}\r\r'
            b': keepalive comment\rdata: {"choices":[{"delta":{"content":"D"},"finish_reason":"stop"}]}\r',
            b'\n\ndata: [DONE]\n',
        ]
        res_mixed = read_completion(_ChunkResp(mixed_chunks), lambda _n: None)
        self.assertEqual(res_mixed["choices"][0]["message"]["content"], "ABCD")
        self.assertEqual(res_mixed["choices"][0]["finish_reason"], "stop")

    # ------------------------------------------------------------------
    # Win 9: ModelSessions bounded LIFO pool + TLS reuse + KeepAliveHTTPAdapter on TextModel
    # ------------------------------------------------------------------
    def test_9_model_sessions_lifo_tls_reuse_bounds_and_text_model_keepalive(self):
        # (a) Bounded LIFO reuse across ephemeral threads on real localhost TLS + 40ms simulated RTT
        cert_path = self.root / "r6-cert.pem"
        key_path = self.root / "r6-key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key_path), "-out", str(cert_path),
                "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        connections_opened = [0]

        class _TLSHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", f"sid={secrets.token_hex(4)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        class _CountingTLSServer(LoopbackThreadingHTTPServer):
            allow_reuse_address = True

            def get_request(self):
                sock, addr = super().get_request()
                connections_opened[0] += 1
                time.sleep(0.04)  # Simulated 40ms WAN TCP+TLS RTT penalty on new connections
                return sock, addr

        srv = _CountingTLSServer(("127.0.0.1", 0), _TLSHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert_path), str(key_path))
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        port = srv.server_address[1]
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        sessions = ModelSessions(max_idle=4)
        self.addCleanup(sessions.close)
        seen_ids = []
        errors = []

        for _ in range(12):
            def _ephemeral():
                try:
                    with sessions.acquire() as s:
                        self.assertEqual(len(s.cookies), 0, "Cookies must be cleared before reuse")
                        seen_ids.append(id(s))
                        r = s.get(f"https://127.0.0.1:{port}/ping", verify=str(cert_path), timeout=5)
                        self.assertEqual(r.status_code, 200)
                except Exception as exc:
                    errors.append(exc)

            th = threading.Thread(target=_ephemeral)
            th.start()
            th.join(timeout=5.0)
        self.assertFalse(errors, f"Ephemeral TLS errors: {errors}")
        self.assertEqual(connections_opened[0], 1, "All 12 ephemeral threads must reuse 1 TLS socket")
        self.assertEqual(len(set(seen_ids)), 1)

        # (b) Concurrency isolation + max_idle=4 upper bound under 12-thread burst
        barrier = threading.Barrier(12, timeout=5.0)
        concurrent_ids = []
        id_lock = threading.Lock()

        def _burst(_i):
            with sessions.acquire() as s:
                with id_lock:
                    concurrent_ids.append(id(s))
                barrier.wait()

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(_burst, range(12)))
        self.assertEqual(len(set(concurrent_ids)), 12, "Concurrent callers must never share a Session")
        self.assertLessEqual(len(sessions.sessions), 4, "Idle pool must stay bounded by max_idle=4")
        sessions.retire()
        self.assertEqual(len(sessions.sessions), 0)

        # (c) TextModel._call_once mounts KeepAliveHTTPAdapter on its acquired Session
        budget = ModelBudget(self.root / "tm_budget.sqlite3", limit="unlimited")
        self.addCleanup(budget.close)
        model = TextModel(budget, ModelService(
            provider="openai_compatible",
            base_url="https://127.0.0.1:9/v1",
            name="synth",
            api_key="fixture-model-key",
            enabled=True,
        ))
        self.addCleanup(model.close)
        captured_adapter = []

        class _OkResp:
            status_code = 200
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size=None):
                yield json.dumps({
                    "choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }).encode("utf-8")

        def spy_post(sess, *args, **kwargs):
            captured_adapter.append(sess.get_adapter("https://127.0.0.1:9/v1/chat/completions"))
            return _OkResp()

        with patch.object(requests.Session, "post", spy_post):
            out = model.call("Return JSON", {"ping": 1})
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(captured_adapter), 1)
        self.assertIsInstance(captured_adapter[0], KeepAliveHTTPAdapter)


if __name__ == "__main__":
    unittest.main()
