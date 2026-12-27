"""De-risk regression tests closing all residual P0/P1/P2 hazards in PR #132 and PR #135."""

import gc
import gzip
import http.client
import http.server
import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live import minutes_service
from live import model_stream
from live.feishu_sync import (
    FeishuSync,
    _restricted_meeting_context_windowed,
    _segment_sort_key,
)
from live.model_budget import ModelBudget
from live.obsidian_files import VaultFS, fingerprint
from live.obsidian_share import Shares
from live.provider_settings import ModelService, SearchService, Services
from live.source_reader import restricted_meeting_context
from live.speaker_local import (
    DEFAULT_MODEL_GENERATION,
    MEETING_KIND,
    NativeVaultHealthReport,
    PROFILE_KIND,
    SAMPLE_KIND,
    SpeakerLocalSettingsUpdate,
)
from live.store import (
    LiveError,
    LiveStore,
    WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE,
    WB_SEG_REORDERED_MID_EXPR,
    WB_SEG_REORDERED_WHERE,
    encode,
)
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class _FakeSocket:
    def __init__(self, initial_timeout=180.0):
        self.timeout = initial_timeout
        self.set_history = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value
        self.set_history.append(value)


class _FakeRawResponse:
    def __init__(self, headers, chunks, initial_timeout=180.0):
        self.headers = headers
        self._chunks = list(chunks)
        self.sock = _FakeSocket(initial_timeout)
        self.raw = SimpleNamespace(
            _connection=SimpleNamespace(sock=self.sock),
            _fp=None,
            chunked=True,
        )

    def iter_content(self, chunk_size=None):
        yield from self._chunks


class DeriskNetSql132135Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.root.chmod(0o700)
        self.state_dir = self.root / "state"
        self.output_root = self.root / "meetings"
        self.state_dir.mkdir(mode=0o700)
        self.output_root.mkdir(mode=0o700)
        self.db_path = self.state_dir / "state.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.output_root,
                "WORKBENCH_SPEAKER_LOCAL_TOKEN": "synthetic-speaker-local-token-123456",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "minutes_v2": True,
                    "audio_enabled": True,
                },
            },
        )
        self.store = self.app.extensions["live_store"]
        self.wb = self.app.extensions["workbench"]
        self.seed = self.store.seed(title="合成降险回归项目", fixture=True)
        self.owner_token = self.seed["members"][0]["token"]
        self.member_token = self.seed["members"][1]["token"]
        self.agent_token = self.seed["members"][3]["token"]
        self.owner = self.store.authenticate(self.owner_token)
        self.agent = self.store.authenticate(self.agent_token)
        self.pid = self.seed["project_id"]
        self.client = self.app.test_client()
        self.owner_h = {"Authorization": f"Bearer {self.owner_token}"}
        self.agent_h = {"Authorization": f"Bearer {self.agent_token}"}

    # ------------------------------------------------------------------
    # A1: N -> N-1 -> N downgrade never stalls next_audio_archive
    # ------------------------------------------------------------------
    def test_a1_n_to_n_minus_1_to_n_audio_archive_never_stalls(self):
        m_compact = self.wb.create(self.owner, NewMeeting(title="降级紧致JSON录音", data_scope="synthetic"))
        m_spaced = self.wb.create(self.owner, NewMeeting(title="降级带空格JSON录音", data_scope="synthetic"))
        m_cleanup = self.wb.create(self.owner, NewMeeting(title="降级清理态录音", data_scope="synthetic"))

        # Simulate N -> N-1 downgrade: meeting row carries stale audio_archive_pending=False
        # written while active, then N-1 ends the meeting with pending/converting/cleanup tracks
        # without updating audio_archive_pending.
        with self.store.transaction() as db:
            for m_obj, archive_state, spaced in (
                (m_compact, "pending", False),
                (m_spaced, "converting", True),
                (m_cleanup, "cleanup", False),
            ):
                row = self.store._get(db, "wb_meeting", m_obj["id"])
                row["state"] = "ended"
                row["audio_archive_pending"] = False  # Stale N flag left behind by N-1!
                row["recordings"] = [{
                    "id": f"ep-{archive_state}:system",
                    "epoch": f"ep-{archive_state}",
                    "source": "system",
                    "state": "saved",
                    "archive_state": archive_state,
                    "path": f"{row['directory']}/01-原始音频-system-{archive_state}.caf",
                }]
                raw_json = json.dumps(row, ensure_ascii=False) if spaced else encode(row)
                db.execute(
                    "UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?",
                    (raw_json, m_obj["id"]),
                )

        # All 3 must be picked up sequentially via idx_wb_m_audio_arch_pend_v2
        found = []
        for _ in range(3):
            item = self.wb.next_audio_archive()
            self.assertIsNotNone(item)
            found.append(item)
            mid, rid = item
            with self.store.transaction() as db:
                row = self.store._get(db, "wb_meeting", mid)
                for rec in row["recordings"]:
                    if rec["id"] == rid:
                        rec["archive_state"] = "archived"
                self.wb._save(db, row)
                # _save must not write back stale derived audio_archive_pending
                stored = self.store._get(db, "wb_meeting", mid)
                self.assertNotIn("audio_archive_pending", stored)

        self.assertEqual(
            set(found),
            {
                (m_compact["id"], "ep-pending:system"),
                (m_spaced["id"], "ep-converting:system"),
                (m_cleanup["id"], "ep-cleanup:system"),
            },
        )
        self.assertIsNone(self.wb.next_audio_archive())

        # Standalone LiveStore (without FeishuSync) already has wb_feishu_dispatch and v2 sparse indexes
        standalone_db = self.state_dir / "standalone.sqlite3"
        standalone = LiveStore(standalone_db)
        self.addCleanup(standalone.close)
        with standalone.read_transaction() as db:
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("wb_feishu_dispatch", idxs)
            self.assertIn("idx_wb_m_audio_arch_pend_v2", idxs)
            self.assertIn("idx_wb_m_summary_state_v2", idxs)
            self.assertIn("idx_wb_m_audit_state_v2", idxs)
            self.assertIn("idx_wb_m_coord_state_v2", idxs)
            self.assertIn("idx_wb_m_merged_state_v2", idxs)
            plan = " | ".join(
                str(r[3])
                for r in db.execute(
                    f"EXPLAIN QUERY PLAN SELECT data FROM records INDEXED BY idx_wb_m_audio_arch_pend_v2 WHERE {WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE}"
                ).fetchall()
            )
            self.assertIn("idx_wb_m_audio_arch_pend_v2", plan)
            # Fresh store must not poison sqlite_stat1 with tiny-table stats causing SCAN records
            pk_plan = " | ".join(
                str(r[3])
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?",
                    ("wb-1:", "wb-1;"),
                ).fetchall()
            )
            self.assertNotEqual(pk_plan, "SCAN records")

    # ------------------------------------------------------------------
    # A2: _deletion_directory blocks /./ and // non-canonical path bypasses
    # ------------------------------------------------------------------
    def test_a2_deletion_directory_blocks_dot_and_double_slash_paths(self):
        m1 = self.wb.create(self.owner, NewMeeting(title="主删除保护会议", data_scope="synthetic"))
        m2 = self.wb.create(self.owner, NewMeeting(title="非规范路径引用会议", data_scope="synthetic"))
        out_root = str(self.output_root.resolve())
        m1_dir = m1["directory"]
        m1_abs = self.output_root / m1_dir
        marker = m1_abs / "keep.txt"
        marker.write_text("synthetic-keep", encoding="utf-8")

        non_canonical_cases = [
            (f"{out_root}/./{m1_dir}", "child-dir"),
            (f"{out_root}//{m1_dir}", "child-dir"),
            (f"{out_root}/{m1_dir}/.", "child-dir"),
            (out_root, f"./{m1_dir}"),
            (out_root, f"{m1_dir}//sub"),
        ]
        for other_root, other_dir in non_canonical_cases:
            with self.store.transaction() as db:
                row2 = self.store._get(db, "wb_meeting", m2["id"])
                row2["output_root"] = other_root
                row2["directory"] = other_dir
                self.store._put(db, "wb_meeting", m2["id"], row2)
            with self.assertRaises(LiveError, msg=f"Failed to block {(other_root, other_dir)}") as ctx:
                self.wb.deletion_preview(self.owner, m1["id"])
            self.assertEqual(ctx.exception.status, 409)
            self.assertTrue(marker.exists(), "Protected meeting directory must remain untouched")

    # ------------------------------------------------------------------
    # A4: Feishu null transcript_order, null event_seq, tied event_seq pagination,
    #     keyset cursor pending(), and offline runtime 2.5s backoff
    # ------------------------------------------------------------------
    def test_a4_feishu_null_order_tied_seq_keyset_cursor_and_offline_backoff(self):
        # 1) _segment_sort_key handles explicit null transcript_order and event_seq
        self.assertEqual(_segment_sort_key({"event_seq": 7, "transcript_order": None}), (7, 7))
        self.assertEqual(_segment_sort_key({"event_seq": None, "transcript_order": None}), (0, 0))
        self.assertEqual(_segment_sort_key({"event_seq": None, "transcript_order": 4}), (4, 0))

        # 2) WB_SEG_REORDERED_WHERE catches event_seq IS NULL, and tied event_seq across >8 rows
        m = self.wb.create(self.owner, NewMeeting(title="飞书边界与并列翻页验证", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            # 14 segments sharing event_seq=50 (exceeds LIMIT 8 page size!)
            for i in range(1, 15):
                sid = f"tie-{i:02d}"
                text = "这段话不要外发，内部保密材料。" if i == 11 else f"常规发言 {i}"
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": mid,
                    "type": "transcript.final", "revision": 1, "event_seq": 50,
                    "transcript_order": None, "text": text,
                }
                self.store._put(db, "wb_segment", f"{mid}:{sid}", seg)
            # Reordered segment with event_seq=None and transcript_order=60 carrying restricted speech
            self.store._put(db, "wb_segment", f"{mid}:nullseq-reord", {
                "id": "nullseq-reord", "segment_id": "nullseq-reord", "meeting_id": mid,
                "type": "transcript.final", "revision": 1, "event_seq": None,
                "transcript_order": 60, "text": "内部保密不要外发给客户。",
            })
            # Normal segment right after transcript_order=60
            self.store._put(db, "wb_segment", f"{mid}:after-61", {
                "id": "after-61", "segment_id": "after-61", "meeting_id": mid,
                "type": "transcript.final", "revision": 1, "event_seq": 61,
                "text": "普通跟进语句。",
            })

        with self.store.read_transaction() as db:
            # Verify idx_wb_seg_reordered_v2 includes nullseq-reord
            reord_rows = [
                r[0]
                for r in db.execute(
                    f"SELECT id FROM records INDEXED BY idx_wb_seg_reordered_v2 "
                    f"WHERE {WB_SEG_REORDERED_WHERE} AND {WB_SEG_REORDERED_MID_EXPR}=?",
                    (mid,),
                )
            ]
            self.assertIn(f"{mid}:nullseq-reord", reord_rows)

            meeting = self.store._get(db, "wb_meeting", mid)
            all_final = sorted(
                (
                    json.loads(r[0])
                    for r in db.execute(
                        "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<? "
                        "AND json_extract(data,'$.type')='transcript.final'",
                        (mid + ":", mid + ";"),
                    )
                ),
                key=lambda s: (*_segment_sort_key(s), f"{mid}:{s['id']}"),
            )
            for sid in ("tie-01", "tie-09", "tie-10", "tie-11", "tie-12", "tie-14", "after-61"):
                refs = [{"segment_id": sid, "revision": 1}]
                self.assertEqual(
                    _restricted_meeting_context_windowed(db, meeting, refs),
                    restricted_meeting_context(all_final, refs),
                    f"Parity mismatch on {sid}",
                )
            # after-61 MUST see nullseq-reord as its immediate predecessor -> restricted=True!
            self.assertTrue(_restricted_meeting_context_windowed(db, meeting, [{"segment_id": "after-61", "revision": 1}]))

        # 3) FeishuSync.pending() keyset cursor prevents concurrent insert drift/duplicates
        sync = self.wb.feishu_sync
        base_ts = 1_800_000_000.0
        with self.store.transaction() as db:
            for i in range(25):
                jid = f"delivery-ks-{i:02d}"
                self.store._put(db, "wb_feishu_job", jid, {
                    "id": jid, "project_id": self.pid, "title": f"待确认任务 {i}",
                    "state": "awaiting", "created_at": base_ts + i, "updated_at": base_ts + i,
                })
        page1 = sync.pending(self.owner, 0)
        self.assertTrue(page1["more"])
        self.assertEqual(len(page1["items"]), 20)
        self.assertTrue(page1["next_cursor"])

        # Concurrent newer jobs arrive at top before fetching page 2 via keyset cursor
        with self.store.transaction() as db:
            for j in range(3):
                jid = f"delivery-ks-new-{j}"
                self.store._put(db, "wb_feishu_job", jid, {
                    "id": jid, "project_id": self.pid, "title": f"并发新增任务 {j}",
                    "state": "awaiting", "created_at": base_ts + 100 + j, "updated_at": base_ts + 100 + j,
                })

        # Keyset cursor returns exact remaining 5 items with ZERO overlap!
        page2 = sync.pending(self.owner, 0, cursor=page1["next_cursor"])
        self.assertFalse(page2["more"])
        self.assertIsNone(page2["next_cursor"])
        ids1 = [item["id"] for item in page1["items"]]
        ids2 = [item["id"] for item in page2["items"]]
        self.assertEqual(len(ids2), 5)
        self.assertEqual(set(ids1) & set(ids2), set())
        self.assertEqual(ids2, [f"delivery-ks-{i:02d}" for i in range(4, -1, -1)])

        # HTTP endpoint accepts ?cursor=... and backward-compatible ?offset=20
        http_p2 = self.client.get(
            f"/live/v2/feishu/pending?cursor={page1['next_cursor']}",
            headers=self.owner_h,
        )
        self.assertEqual(http_p2.status_code, 200)
        self.assertEqual([i["id"] for i in http_p2.json["items"]], ids2)
        http_off = self.client.get("/live/v2/feishu/pending?offset=20", headers=self.owner_h)
        self.assertEqual(http_off.status_code, 200)
        self.assertEqual(len(http_off.json["items"]), 8)

        # 4) Offline runtime (model=None OR model_enabled=False) does not lock tick() at 0.25s
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["state"] = "ended"
            mm["coordinator_state"] = "pending"
            mm["claim_audit"] = {"state": "pending", "generation": 1}
            self.wb._save(db, mm)

        self.wb.capabilities["model_enabled"] = False
        rt_none = WorkbenchRuntime(self.wb, model=None, researcher=None)
        self.addCleanup(rt_none.close)
        self.assertFalse(rt_none.tick())

        # Also test with non-None model object when capabilities["model_enabled"] is False
        rt_disabled = WorkbenchRuntime(self.wb, model=object(), researcher=None)
        self.addCleanup(rt_disabled.close)
        self.assertFalse(rt_disabled.tick())

        # Verify _run() backs off 0.25 -> 0.5 -> 1.0 -> 2.0 -> 2.5
        waits = []
        orig_wait = rt_none.wake_event.wait

        def fake_wait(timeout=None):
            waits.append(timeout)
            if len(waits) >= 6:
                rt_none.stop_event.set()
            return False

        rt_none.wake_event.wait = fake_wait
        try:
            rt_none._run()
        finally:
            rt_none.wake_event.wait = orig_wait
        self.assertEqual(waits[:5], [0.25, 0.5, 1.0, 2.0, 2.5])
        self.assertEqual(waits[5], 2.5)

    # ------------------------------------------------------------------
    # B1: obsidian_share pre-connect outside locks + locked recheck/write +
    #     zero budget deduction on connect failure + weakref.finalize cleanup
    # ------------------------------------------------------------------
    def _setup_obsidian_share(self, base_url):
        m = self.wb.create(self.owner, NewMeeting(title="笔记库安全外发门禁", data_scope="synthetic"))
        mid = m["id"]
        cfg = ModelService(
            enabled=True,
            provider="openai_compatible",
            base_url=base_url,
            name="synthetic-model",
            api_key="synthetic-key",
            timeout_seconds=20,
        )
        self.wb.provider_settings.current = Services(search=SearchService(), model=cfg)
        self.wb.meeting_ask.sync_recipient()
        recipient = self.wb.meeting_ask.current_recipient()["recipient_id"]
        with self.store.transaction() as db:
            mrow = self.store._get(db, "wb_meeting", mid)
            mrow["permissions"] = {"model": True, "model_recipient": recipient, "updated_at": 10}
            self.store._put(db, "wb_meeting", mid, mrow)

        budget = ModelBudget(path=str(self.root / f"obs-b-{time.time_ns()}.sqlite3"), limit=2)
        self.addCleanup(budget.close)
        tm = TextModel(budget, cfg)
        self.addCleanup(tm.close)
        self.wb.runtime = SimpleNamespace(model=tm, stop_event=threading.Event())

        vault_root = (self.root / f"vault-{time.time_ns()}").resolve()
        (vault_root / ".obsidian").mkdir(parents=True)
        (vault_root / "notes").mkdir(parents=True)
        note_line = "合成笔记正文：验证预建连与发前串行校验。"
        (vault_root / "notes" / "n.md").write_text(note_line + "\n", encoding="utf-8")
        ident = VaultFS.identify(vault_root)
        vid = "vault-derisk-1"
        grant_state = {
            "id": vid,
            "root": str(vault_root),
            "identity": ident,
            "epoch": 1,
            "paused": False,
            "read_folders": ["notes"],
            "purposes": ["ask"],
        }

        class _Svc:
            def __init__(self, wb, store):
                self.wb = wb
                self.store = store

            def grant(self, _db, _p, _vid):
                return dict(grant_state)

        shares = Shares(_Svc(self.wb, self.store))
        hit = {
            "path": "notes/n.md",
            "line": 1,
            "vault_lineage": {"block_id": "blk-1", "digest": fingerprint(note_line.encode())},
        }

        def make_ticket():
            shares.remember(self.owner, grant_state, "ask", hit)
            return shares.preview(
                self.owner,
                mid,
                vid,
                {
                    "purpose": "ask",
                    "question": "提取要点",
                    "selection": [{"block_id": "blk-1", "path": "notes/n.md", "line": 1}],
                },
            )["ticket"]

        return mid, vid, grant_state, shares, budget, make_ticket

    def test_b1_obsidian_share_revoke_during_connect_and_zero_budget_on_connect_fail(self):
        from concurrent.futures import ThreadPoolExecutor

        mid, vid, grant_state, shares, budget, make_ticket = self._setup_obsidian_share(
            "http://127.0.0.1:19999/v1"
        )
        request_calls = []

        # Case 1: Revocation during DNS/TCP connect blocks 100% of outbound bytes & refunds budget
        class _RevokeDuringConnectConn:
            sock = None

            def __init__(self, host, port, timeout=None):
                pass

            def connect(self):
                # Revoke grant while pre-connecting outside locks!
                grant_state["paused"] = True

            def request(self, *args, **kwargs):
                request_calls.append(args)

            def getresponse(self):
                raise AssertionError("Must never reach getresponse after revocation")

            def close(self):
                pass

        def _budget_used():
            return budget._conn().execute("SELECT COUNT(*) FROM requests").fetchone()[0]

        t1 = make_ticket()
        with patch("live.obsidian_share.http.client.HTTPConnection", _RevokeDuringConnectConn):
            with self.assertRaises(LiveError) as ctx:
                shares.send(self.owner, mid, vid, {"ticket": t1, "consent": True})
        self.assertIn(ctx.exception.status, (403, 409))
        self.assertEqual(request_calls, [], "Zero bytes may be sent after revocation during connect")
        self.assertEqual(_budget_used(), 0, "Budget must not be deducted when revoked before write")

        # Case 2: DNS/connect failure refunds budget (0 bytes sent -> 0 budget used)
        grant_state["paused"] = False

        class _FailConnectConn:
            sock = None

            def __init__(self, host, port, timeout=None):
                pass

            def connect(self):
                raise socket.gaierror("synthetic dns fail")

            def request(self, *args, **kwargs):
                request_calls.append(args)

            def close(self):
                pass

        t2 = make_ticket()
        with patch("live.obsidian_share.http.client.HTTPConnection", _FailConnectConn):
            with self.assertRaises(LiveError) as ctx2:
                shares.send(self.owner, mid, vid, {"ticket": t2, "consent": True})
        self.assertEqual(ctx2.exception.status, 502)
        self.assertEqual(request_calls, [])
        self.assertEqual(_budget_used(), 0, "Connect failure with 0 bytes sent must not consume budget")

        # Case 3: Slow pre-connect does NOT block concurrent SQLite write lock or provider_settings.lock
        in_connect = threading.Event()
        release_connect = threading.Event()

        def pause(entered, release, stage):
            entered.set()
            self.assertTrue(release.wait(timeout=3.0), f"Lock probe did not finish during {stage}")

        def check_committed(kind):
            with self.store.read_transaction() as db:
                self.assertEqual(self.store._get(db, kind, "k"), {"ok": True}, kind)

        def send_during(connection, check, *releases):
            body = {"ticket": make_ticket(), "consent": True}
            with (
                patch("live.obsidian_share.http.client.HTTPConnection", connection),
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                sending = pool.submit(shares.send, self.owner, mid, vid, body)
                try:
                    check()
                finally:
                    # Always unblock and join the sender before restoring the global HTTP class.
                    for release in releases:
                        release.set()
                    reply = sending.result(timeout=3.0)
            self.assertEqual(reply["text"], "预建连锁隔离成功")

        class _OkResp:
            status = 200

            def __init__(self):
                self._body = json.dumps(
                    {"choices": [{"message": {"content": '{"text":"预建连锁隔离成功"}'}}]}
                ).encode()
                self._sent = False

            def read(self, _n):
                if self._sent:
                    return b""
                self._sent = True
                return self._body

        class _SlowConnectConn:
            sock = None

            def __init__(self, host, port, timeout=None):
                pass

            def connect(self):
                pause(in_connect, release_connect, "connect")

            def request(self, *args, **kwargs):
                request_calls.append(args)

            def getresponse(self):
                return _OkResp()

            def close(self):
                pass

        def check_connect():
            self.assertTrue(in_connect.wait(timeout=3.0))
            t0 = time.perf_counter()
            with self.store.transaction() as db:
                acquired = time.perf_counter()
                self.store._put(db, "wb_probe_preconnect", "k", {"ok": True})
                written = time.perf_counter()
            committed = time.perf_counter()
            with self.wb.provider_settings.lock:
                pass
            done = time.perf_counter()
            self.assertLess(
                (done - t0) * 1000, 100.0,
                f"Pre-connect: checkout/lock {(acquired - t0) * 1000:.1f}ms, "
                f"put {(written - acquired) * 1000:.1f}ms, commit/release {(committed - written) * 1000:.1f}ms, "
                f"settings {(done - committed) * 1000:.1f}ms",
            )
            check_committed("wb_probe_preconnect")

        send_during(_SlowConnectConn, check_connect, release_connect)
        self.assertEqual(_budget_used(), 1)

        # Case 4: Strict pre-send gate holds SQLite write lock during conn.request()
        # and releases BOTH locks before conn.getresponse()!
        in_write = threading.Event()
        release_write = threading.Event()
        in_response = threading.Event()
        release_response = threading.Event()

        class _GateProofConn:
            sock = None

            def __init__(self, host, port, timeout=None):
                pass

            def connect(self):
                pass

            def request(self, *args, **kwargs):
                pause(in_write, release_write, "request")

            def getresponse(self):
                pause(in_response, release_response, "getresponse")
                return _OkResp()

            def close(self):
                pass

        def check_request_and_response():
            self.assertTrue(in_write.wait(timeout=3.0))
            settings = self.wb.provider_settings.lock
            if settings.acquire(blocking=False):
                settings.release()
                self.fail("Request must hold the settings lock")
            probe_conn = sqlite3.connect(self.db_path, timeout=0.05, isolation_level=None)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    probe_conn.execute("BEGIN IMMEDIATE")
            finally:
                probe_conn.close()

            release_write.set()
            self.assertTrue(in_response.wait(timeout=3.0))
            with self.store.transaction() as db:
                self.store._put(db, "wb_probe_postwrite", "k", {"ok": True})
            with settings:
                pass
            check_committed("wb_probe_postwrite")

        send_during(_GateProofConn, check_request_and_response, release_write, release_response)

        # Case 5: weakref.finalize automatically closes Shares._sessions on GC
        sessions_ref = shares._sessions
        with sessions_ref.acquire():
            pass
        self.assertFalse(sessions_ref.retired)
        del make_ticket, send_during, shares
        gc.collect()
        self.assertTrue(sessions_ref.retired, "weakref.finalize must retire/close _sessions on GC")

    # ------------------------------------------------------------------
    # B2: Cross-process PRAGMA data_version invalidation for _auth_cache + all 5 ETags
    #     AND SpeakerLocal expiry / lease timeout / _vault_health / external delete
    # ------------------------------------------------------------------
    def test_b2_cross_process_data_version_invalidation_and_speaker_local_etag(self):
        m = self.wb.create(self.owner, NewMeeting(title="跨进程一致与声纹ETag测试", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="我们确认本周完成跨进程一致性回归。", segment_id="s1"))
        self.wb.control(self.owner, mid, "end")

        # Enable speaker-local globally and for this meeting, and seed minutes head
        sl = self.wb.speaker_local
        fake_now = [1_800_000_000.0]
        sl.now = lambda: fake_now[0]
        sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True))
        consent_r = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/consent",
            headers=self.owner_h,
            json={"enabled": True},
        )
        self.assertEqual(consent_r.status_code, 200)

        with self.store.transaction() as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            _, _, cur_digest = minutes_service.snapshot(self.wb, db, m_row)
            db.execute(
                "INSERT INTO wb_minutes_run VALUES (?,?,?,?,?,?)",
                (self.pid, mid, "run-ext", cur_digest, json.dumps({"expected": 1, "extract": 1, "review": 1}), fake_now[0]),
            )
            db.execute("INSERT OR REPLACE INTO wb_minutes_head VALUES (?,?,?,?)", (self.pid, mid, "run-ext", 1))

        # 1) Warm all 5 ETag endpoints and verify 304 when unchanged
        endpoints = [
            "/live/v2/home",
            f"/live/v2/meetings/{mid}/snapshot",
            f"/live/v2/meetings/{mid}/minutes?section=focus",
            "/live/v2/settings/business-memory",
            f"/live/v2/meetings/{mid}/speaker-local",
        ]
        etags = {}
        for ep in endpoints:
            r1 = self.client.get(ep, headers=self.owner_h)
            self.assertEqual(r1.status_code, 200, ep)
            self.assertTrue(r1.headers.get("ETag"), ep)
            etags[ep] = r1.headers["ETag"]
            r2 = self.client.get(ep, headers={**self.owner_h, "If-None-Match": etags[ep]})
            self.assertEqual(r2.status_code, 304, ep)

        # 2) External independent sqlite3.connect writes to DB -> ALL 5 endpoints MUST immediately return 200!
        ext = sqlite3.connect(self.db_path, timeout=5)
        try:
            ext.execute("BEGIN IMMEDIATE")
            ext.execute(
                "INSERT OR REPLACE INTO records VALUES ('wb_ext_probe', 'p1', ?)",
                (encode({"ts": 1}),),
            )
            ext.execute("COMMIT")
        finally:
            ext.close()

        for ep in endpoints:
            r3 = self.client.get(ep, headers={**self.owner_h, "If-None-Match": etags[ep]})
            self.assertEqual(r3.status_code, 200, f"Stale 304 on {ep} after external DB write!")
            self.assertNotEqual(r3.headers.get("ETag"), etags[ep], ep)
            etags[ep] = r3.headers["ETag"]

        # 3) External sqlite3.connect disables a member -> _auth_cache immediately invalidated (401)!
        member_obj = self.store.authenticate(self.member_token)
        self.assertTrue(member_obj["enabled"])
        ext = sqlite3.connect(self.db_path, timeout=5)
        try:
            ext.execute("BEGIN IMMEDIATE")
            raw_mem = ext.execute(
                "SELECT data FROM records WHERE kind='member' AND id=?",
                (member_obj["id"],),
            ).fetchone()[0]
            disabled = json.loads(raw_mem)
            disabled["enabled"] = False
            ext.execute(
                "UPDATE records SET data=? WHERE kind='member' AND id=?",
                (encode(disabled), member_obj["id"]),
            )
            ext.execute("COMMIT")
        finally:
            ext.close()

        with self.assertRaises(LiveError) as auth_ctx:
            self.store.authenticate(self.member_token)
        self.assertEqual(auth_ctx.exception.status, 401)

        # 4) SpeakerLocal sample expiry invalidates ETag immediately (zero 60s blind spot)
        pid_prof = "a" * 32
        sid_samp = "b" * 32
        with self.store.transaction() as db:
            self.store._put(db, PROFILE_KIND, pid_prof, {
                "profile_id": pid_prof, "project_id": self.pid, "owner_id": self.owner["id"],
                "display_name": "张工", "state": "active", "version": 1, "created_at": fake_now[0],
            })
            self.store._put(db, SAMPLE_KIND, sid_samp, {
                "sample_id": sid_samp, "profile_id": pid_prof, "project_id": self.pid,
                "owner_id": self.owner["id"], "meeting_id": mid, "state": "active",
                "physical_version": 1, "model_generation": DEFAULT_MODEL_GENERATION,
                "expires_at": fake_now[0] + 20.0, "consent_recorded_at": fake_now[0],
            })
        sl_ep = f"/live/v2/meetings/{mid}/speaker-local"
        r_active = self.client.get(sl_ep, headers=self.owner_h)
        self.assertEqual(r_active.status_code, 200)
        self.assertEqual(r_active.json["active_profile_count"], 1)
        etag_active = r_active.headers["ETag"]

        # Before expiry (t+10s): 304 hit
        fake_now[0] += 10.0
        r_mid = self.client.get(sl_ep, headers={**self.owner_h, "If-None-Match": etag_active})
        self.assertEqual(r_mid.status_code, 304)

        # Past sample expires_at (t+21s): MUST immediately return 200 with active_profile_count=0!
        fake_now[0] += 11.0
        r_exp = self.client.get(sl_ep, headers={**self.owner_h, "If-None-Match": etag_active})
        self.assertEqual(r_exp.status_code, 200)
        self.assertEqual(r_exp.json["active_profile_count"], 0)
        etag_exp = r_exp.headers["ETag"]
        self.assertNotEqual(etag_exp, etag_active)

        # 5) SpeakerLocal running job lease timeout invalidates ETag immediately
        with self.store.transaction() as db:
            mstate = self.store._get(db, MEETING_KIND, mid)
            mstate["version"] = int(mstate.get("version", 0)) + 1
            mstate["analysis_job"] = {
                "job_id": "job-lease-1",
                "state": "running",
                "attempt": 1,
                "updated_at": fake_now[0],
                "lease_expires_at": fake_now[0] + 12.0,
            }
            self.store._put(db, MEETING_KIND, mid, mstate)
        r_run = self.client.get(sl_ep, headers=self.owner_h)
        self.assertEqual(r_run.status_code, 200)
        self.assertEqual(r_run.json["analysis"]["state"], "running")
        etag_run = r_run.headers["ETag"]
        fake_now[0] += 13.0
        r_to = self.client.get(sl_ep, headers={**self.owner_h, "If-None-Match": etag_run})
        self.assertEqual(r_to.status_code, 200)
        self.assertEqual(r_to.json["analysis"]["state"], "failed")

        # 6) SpeakerLocal in-memory _vault_health change invalidates ETag immediately
        etag_pre_vh = r_to.headers["ETag"]
        sl.record_vault_health(
            self.agent,
            NativeVaultHealthReport(
                vault_cohort_digest="d" * 32,
                status="key_unavailable",
                unsigned_standard_workspace=False,
                colliding_profiles=[],
            ),
        )
        r_vh = self.client.get(sl_ep, headers={**self.owner_h, "If-None-Match": etag_pre_vh})
        self.assertEqual(r_vh.status_code, 200)
        self.assertNotEqual(r_vh.headers["ETag"], etag_pre_vh)
        etag_vh = r_vh.headers["ETag"]

        # 7) External meeting deletion immediately returns 404 (not 304)
        ext = sqlite3.connect(self.db_path, timeout=5)
        try:
            ext.execute("BEGIN IMMEDIATE")
            ext.execute("DELETE FROM records WHERE kind='wb_meeting' AND id=?", (mid,))
            ext.execute("COMMIT")
        finally:
            ext.close()
        r_del = self.client.get(sl_ep, headers={**self.owner_h, "If-None-Match": etag_vh})
        self.assertEqual(r_del.status_code, 404)

    # ------------------------------------------------------------------
    # B3: model_stream non-streaming preserves timeout + streaming honors
    #     timeout_seconds + lone \r & multi-byte UTF-8 fuzz
    # ------------------------------------------------------------------
    def test_b3_model_stream_timeout_bounds_and_cr_utf8_fuzz(self):
        # 1) Non-streaming response MUST NOT have its socket timeout lowered to 35s
        payload = json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode("utf-8")
        non_stream_resp = _FakeRawResponse({"Content-Type": "application/json"}, [payload], initial_timeout=180.0)
        res = model_stream.read_completion(non_stream_resp, lambda _n: None, timeout_seconds=180.0)
        self.assertEqual(res["choices"][0]["message"]["content"], '{"ok":true}')
        self.assertEqual(non_stream_resp.sock.timeout, 180.0)
        self.assertEqual(non_stream_resp.sock.set_history, [])

        # 2) Streaming response respects caller timeout_seconds (bounded in [35, 90])
        sse_ok = (
            b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        stream_120 = _FakeRawResponse({"Content-Type": "text/event-stream"}, [sse_ok], initial_timeout=180.0)
        model_stream.read_completion(stream_120, lambda _n: None, timeout_seconds=120.0)
        self.assertEqual(stream_120.sock.timeout, 90.0)

        stream_60 = _FakeRawResponse({"Content-Type": "text/event-stream"}, [sse_ok], initial_timeout=180.0)
        model_stream.read_completion(stream_60, lambda _n: None, timeout_seconds=60.0)
        self.assertEqual(stream_60.sock.timeout, 60.0)

        # 3) Lone \r, split \r + \n, trailing \r without LF, and multi-byte UTF-8 1..7 byte chunk fuzz
        text_cn = "中文多字节校验🚀：长思考模型与孤立回车测试①②③。"
        frame1 = ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text_cn[:12]}}]}, ensure_ascii=False)).encode("utf-8")
        frame2 = ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text_cn[12:]}}]}, ensure_ascii=False)).encode("utf-8")
        frame3 = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}'

        wire_variants = [
            frame1 + b"\r\r" + frame2 + b"\r\r" + frame3 + b"\r\rdata: [DONE]\r",  # lone \r + trailing \r
            frame1 + b"\r\n\r\n" + frame2 + b"\r\n\r\n" + frame3 + b"\r\n\r\ndata: [DONE]",  # \r\n + no trailing EOL
            frame1 + b"\r\r" + frame2 + b"\n\n" + frame3 + b"\r\n\r\n",  # mixed terminators, no [DONE]
        ]
        for wire in wire_variants:
            for step in (1, 2, 3, 5, 7, 19, len(wire)):
                chunks = [wire[i:i + step] for i in range(0, len(wire), step)]
                resp = _FakeRawResponse({"Content-Type": "text/event-stream"}, chunks)
                got = model_stream.read_completion(resp, lambda _n: None)
                self.assertEqual(got["choices"][0]["message"]["content"], text_cn)

    # ------------------------------------------------------------------
    # B4: live_api HEAD not compressed, gzip; q = 0 rejected, weak ETag + 304
    # ------------------------------------------------------------------
    def test_b4_live_api_head_q_whitespace_and_rfc9110_weak_etag_304(self):
        m = self.wb.create(self.owner, NewMeeting(title="RFC9110 压缩与弱ETag校验", data_scope="synthetic"))
        mid = m["id"]
        for i in range(40):
            self.wb.utterance(
                self.owner,
                mid,
                Utterance(text=f"第{i}条合成发言：验证 HEAD 不压缩、q=0 空格解析与弱 ETag 304。", segment_id=f"s-{i}"),
            )

        snap_url = f"/live/v2/meetings/{mid}/snapshot"

        # 1) HEAD with Accept-Encoding: gzip must NOT compress
        head_r = self.client.head(snap_url, headers={**self.owner_h, "Accept-Encoding": "gzip"})
        self.assertEqual(head_r.status_code, 200)
        self.assertNotIn("Content-Encoding", head_r.headers)

        # 2) gzip; q = 0 (with spaces around '=') and malformed q must NOT compress
        for bad_ae in ("gzip; q = 0", "gzip; q = 0.000", "deflate, gzip ; q = 0.0", "gzip; q = nope"):
            r = self.client.get(snap_url, headers={**self.owner_h, "Accept-Encoding": bad_ae})
            self.assertEqual(r.status_code, 200, bad_ae)
            self.assertNotIn("Content-Encoding", r.headers, bad_ae)
            self.assertTrue(r.headers["ETag"].startswith('"'), bad_ae)

        # 3) gzip; q = 0.5 compresses AND weakens strong ETag to W/"..."
        gz_r = self.client.get(snap_url, headers={**self.owner_h, "Accept-Encoding": "gzip; q = 0.5"})
        self.assertEqual(gz_r.status_code, 200)
        self.assertEqual(gz_r.headers.get("Content-Encoding"), "gzip")
        weak_etag = gz_r.headers.get("ETag", "")
        self.assertTrue(weak_etag.startswith('W/"'), f"Expected weak ETag after gzip, got {weak_etag!r}")
        self.assertEqual(json.loads(gzip.decompress(gz_r.data))["meeting"]["id"], mid)

        # 4) If-None-Match with W/"..." (and -gzip variant) returns 304 and echoes matched tag
        r304_weak = self.client.get(
            snap_url,
            headers={**self.owner_h, "Accept-Encoding": "gzip", "If-None-Match": weak_etag},
        )
        self.assertEqual(r304_weak.status_code, 304)
        self.assertEqual(r304_weak.headers.get("ETag"), weak_etag)
        self.assertNotIn("Content-Encoding", r304_weak.headers)

        strong_etag = weak_etag[2:]
        gzip_variant_etag = strong_etag[:-1] + '-gzip"'
        r304_variant = self.client.get(
            snap_url,
            headers={**self.owner_h, "Accept-Encoding": "gzip", "If-None-Match": gzip_variant_etag},
        )
        self.assertEqual(r304_variant.status_code, 304)
        self.assertEqual(r304_variant.headers.get("ETag"), gzip_variant_etag)


if __name__ == "__main__":
    unittest.main()
