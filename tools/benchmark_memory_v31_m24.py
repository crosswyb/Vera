#!/usr/bin/env python3
"""V3.1 §10.4 & M24 scale and 24 GB local budget benchmark (0 / 200 / 1,000 meetings).

Exercises the real `wt/memory-evolution-v31` production stack (`LiveStore`, `Workbench`,
`BusinessMemory`, `WorkbenchRuntime`, `InMeetingReminderCoordinator`, and loopback HTTP)
inside strictly isolated temporary directories with 100% synthetic data.

Measured budgets per scale (0, 200, 1,000 synthetic meetings):
1. Startup increment paired latency (click-to-capture delta): target p95 <= 50 ms
2. Warm valid cache read latency: target p95 < 10 ms
   Warm pre-meeting continuity summary latency: target p95 <= 1,000 ms (1.0 s)
3. `screen_in_meeting_candidates` local coarse screening (incl. write contention): target p95 <= 15 ms
4. Paired end-to-end `T0-T7` reminder latency (`T6-T0 p95 <= 6 s`, `T6-T1 p95 <= 5 s`,
   `T6-T3 p95 <= 6 s`), plus 3s/5s/6s arrival rates across all should-remind events
   and late/dropped/miss counts (never summing stage percentiles or hiding drops)
5. Idle background runtime write-lock wakeups: target 0 / minute
6. Process peak RSS (MB) and SQLite total footprint (`.sqlite3` + `-wal` + `-shm` MB)
7. Local MLX `ZSJHQwenASR` EOS latency: explicitly reported as `Untested` under
   24 GB unified-memory mutual exclusion (deferred to isolated native `.app` hardware phase).
"""

from __future__ import annotations

import argparse
from collections import Counter
import cProfile
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import pstats
import re
import resource
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from live.memory_evolution import empirical_p95  # noqa: E402
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance  # noqa: E402
from live.workbench_runtime import WorkbenchRuntime  # noqa: E402
from live_api import create_app  # noqa: E402
from tests.loopback_http import LoopbackThreadingHTTPServer  # noqa: E402


SYNTHETIC_CODENAMES = (
    "星桥", "青杉", "蓝鲸", "云帆", "松涛", "白鹭", "珊瑚", "海燕", "银杏", "琥珀",
    "翠竹", "雪峰", "凌云", "沧海", "紫荆", "丹霞", "飞鸿", "远航", "秋水", "澄江",
    "栖霞", "观澜", "长风", "明月", "清泉", "金石", "玉衡", "天枢", "开阳", "瑶光",
    "摇光", "文曲", "武曲", "左辅", "右弼", "南山", "北辰", "东篱", "西岭", "中岳",
)


class _BenchLoopbackServer(LoopbackThreadingHTTPServer):
    request_queue_size = 128


class _FastSyntheticModelHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        req = json.loads(raw)
        user_msg = (req.get("messages") or [{}])[-1].get("content", "")
        slow_delay = getattr(self.server, "simulated_delay_sec", 0.0)
        if slow_delay > 0:
            time.sleep(slow_delay)
        # Return valid InMeetingRefinementSchema JSON for reminder refinement requests.
        reply = {
            "should_alert": "历史回顾" not in user_msg,
            "mode": "action_conflict",
            "alert_kind": "decision_diff",
            "headline": "数量与上次定案不同",
            "summary": "此前已确认生产环境按 3 台服务器执行，保留扩容位。",
            "reason": "发言正准备按不同数量排期",
            "uncertainty": "",
        }
        body = json.dumps({
            "id": "chatcmpl-m24-synthetic",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)}}],
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _quantile(samples: list[float], q: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(float(x) for x in samples)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 4)


def _p95(samples: list[float]) -> float | None:
    val = empirical_p95(samples)
    return round(float(val), 4) if val is not None else None


def _peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(rss / (1024.0 * 1024.0), 2)
    return round(rss / 1024.0, 2)


def _sqlite_footprint_mb(db_path: Path) -> dict[str, float]:
    main_b = db_path.stat().st_size if db_path.exists() else 0
    wal_p = Path(str(db_path) + "-wal")
    shm_p = Path(str(db_path) + "-shm")
    wal_b = wal_p.stat().st_size if wal_p.exists() else 0
    shm_b = shm_p.stat().st_size if shm_p.exists() else 0
    return {
        "sqlite_main_mb": round(main_b / (1024.0 * 1024.0), 3),
        "sqlite_wal_mb": round(wal_b / (1024.0 * 1024.0), 3),
        "sqlite_total_mb": round((main_b + wal_b + shm_b) / (1024.0 * 1024.0), 3),
    }


def _normalize_sql_template(sql: str) -> str:
    collapsed = " ".join(sql.strip().split())
    collapsed = re.sub(r"'[^']*'", "?", collapsed)
    collapsed = re.sub(r"\b\d+\b", "?", collapsed)
    return collapsed[:160]


class _ControllableClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_sec: float) -> float:
        self.now += max(0.0, float(delta_sec))
        return self.now


def _seed_synthetic_corpus(wb: Any, owner: dict[str, Any], rid: str, meeting_count: int) -> None:
    """Seed `meeting_count` realistic ended synthetic meetings & v11 facts via real BusinessMemory."""
    if meeting_count <= 0:
        return
    store = wb.store
    memory = wb.business_memory
    project_id = owner["project_id"]
    base_ts = 1_762_000_000.0

    # Create one template meeting & utterance via real wb.create() / wb.utterance() so all required schema fields match 100%.
    tpl_perms = MeetingPermissions(model=True, model_recipient=rid)
    tpl_mid = wb.create(
        owner,
        NewMeeting(title="合成种子模板", data_scope="synthetic", permissions=tpl_perms),
        require_recipient=True,
    )["id"]
    wb.utterance(owner, tpl_mid, Utterance(segment_id="s1", text="模板定稿语句。"), interactive=True)
    with store.transaction() as db:
        template_doc = dict(store._get(db, "wb_meeting", tpl_mid))
        seg_row = db.execute(
            "SELECT id, data FROM records WHERE kind='wb_segment' AND id>? AND id<? LIMIT 1",
            (f"{tpl_mid}:", f"{tpl_mid};"),
        ).fetchone()
        assert seg_row is not None, "wb.utterance did not persist a wb_segment row"
        template_seg = json.loads(seg_row[1])
        db.execute("DELETE FROM records WHERE kind='wb_segment' AND id=?", (seg_row[0],))
        db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id=?", (tpl_mid,))

    # Seed in batches of 50 to avoid 4,000 fsyncs while running 100% real `_ingest_v11_facts_in`.
    batch_size = 50
    for batch_start in range(0, meeting_count, batch_size):
        batch_end = min(batch_start + batch_size, meeting_count)
        with store.transaction() as db:
            cfg = memory._config(db, project_id)
            for idx in range(batch_start, batch_end):
                codename = SYNTHETIC_CODENAMES[idx % len(SYNTHETIC_CODENAMES)]
                sub_idx = idx // len(SYNTHETIC_CODENAMES)
                initiative = codename if sub_idx == 0 else f"{codename}{sub_idx}期"
                mid = f"m-bench-{idx:04d}"
                day = (idx % 28) + 1
                month = 11 if idx < (meeting_count // 2) else 12
                occ_iso = f"2026-{month:02d}-{day:02d}T10:00:00+08:00"
                known_iso = f"2026-{month:02d}-{day:02d}T10:45:00+08:00"
                count_num = 3 if idx == 0 else ((idx % 4) + 2)
                seg_text = (
                    f"因为前期联调核验，{initiative}项目生产环境最终定为 {count_num} 台服务器，必须保留扩容位。"
                )
                m_ts = base_ts + idx * 3600.0
                meeting_doc = {
                    **template_doc,
                    "id": mid,
                    "project_id": project_id,
                    "title": f"{initiative}容量定案会-{idx:04d}",
                    "state": "ended",
                    "mode": "standard",
                    "data_scope": "synthetic",
                    "input_kind": "live",
                    "created_at": m_ts,
                    "updated_at": m_ts + 1800.0,
                    "ended_at": m_ts + 1800.0,
                    "occurred_at": occ_iso,
                    "time_source": "session_clock",
                    "time_precision": "second",
                    "time_trusted": True,
                    "seq": 2,
                    "generation": 1,
                    "summary": {"state": "local_only"},
                }
                store._put(db, "wb_meeting", mid, meeting_doc)
                seg_doc = {
                    **template_seg,
                    "id": f"{mid}:s1",
                    "meeting_id": mid,
                    "segment_id": "s1",
                    "event_seq": 1,
                    "revision": 1,
                    "speaker": "架构师",
                    "text": seg_text,
                    "audio_start_ms": 1000,
                    "audio_end_ms": 6000,
                    "received_at": m_ts + 10.0,
                }
                store._put(db, "wb_segment", f"{mid}:s1", seg_doc)
                src_key = f"{project_id}:{mid}"
                source = memory._authorize_source(db, src_key, meeting_doc, cfg, automatic=False)
                fact_id = f"fact-bench-{idx:04d}"
                ing = memory._ingest_v11_facts_in(
                    db,
                    project_id,
                    meeting_doc,
                    source,
                    [{
                        "id": fact_id,
                        "modality": "confirmed",
                        "kind": "decision",
                        "initiative": initiative,
                        "subject": f"{initiative}服务器",
                        "aspect_key": "server_count",
                        "scope": "生产环境",
                        "value": f"{count_num} 台服务器",
                        "numeric_value": count_num,
                        "unit": "台",
                        "qualifiers": [{"role": "requirement", "text": "必须保留扩容位", "evidence_ids": [1]}],
                        "changes": [],
                        "evidence_ids": [1],
                    }],
                    recipient_id=rid,
                    known_at=known_iso,
                )
                assert ing["diagnostics"]["accepted"] == 1, f"Seed fact {fact_id} rejected: {ing['diagnostics']}"

    with store.read_transaction() as db:
        fact_cnt = db.execute("SELECT count(*) FROM records WHERE kind='wb_memory_fact'").fetchone()[0]
    assert fact_cnt == meeting_count, f"Expected {meeting_count} wb_memory_fact rows, got {fact_cnt}"


def _profile_coarse_screen_diagnostics(
    wb: Any,
    owner: dict[str, Any],
    active_mid: str,
    rid: str,
) -> dict[str, Any]:
    """Capture SQLite statement counts, EXPLAIN QUERY PLAN, and cProfile hotspots for 1 screening call."""
    sql_counts: Counter[str] = Counter()
    raw_examples: dict[str, tuple[str, tuple[Any, ...]]] = {}

    orig_read_tx = wb.store.read_transaction

    from contextlib import contextmanager

    @contextmanager
    def traced_read_tx():
        with orig_read_tx() as db:
            db.set_trace_callback(lambda stmt: sql_counts.update([_normalize_sql_template(stmt)]))
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    segs = [{"segment_id": "probe-1", "revision": 1, "text": "星桥服务器生产环境还是按 2 台服务器排期吧。"}]
    prof = cProfile.Profile()
    wb.store.read_transaction = traced_read_tx
    try:
        prof.enable()
        wb.business_memory.screen_in_meeting_candidates(owner, active_mid, segs, rid)
        prof.disable()
    finally:
        wb.store.read_transaction = orig_read_tx

    stats = pstats.Stats(prof)
    hotspots: list[dict[str, Any]] = []
    ranked_funcs = sorted(
        stats.stats.items(),
        key=lambda item: item[1][3],  # cumtime
        reverse=True,
    )
    for (filename, lineno, funcname), (_cc, ncalls, tottime, cumtime, _callers) in ranked_funcs:
        rel_file = filename
        try:
            rel_file = Path(filename).resolve().relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel_file = Path(filename).name
        if rel_file.startswith(("live/", "tools/")) or funcname in {"execute", "loads"}:
            hotspots.append({
                "location": f"{rel_file}:{lineno}:{funcname}",
                "ncalls": ncalls,
                "tottime_ms": round(tottime * 1000.0, 3),
                "cumtime_ms": round(cumtime * 1000.0, 3),
            })
        if len(hotspots) >= 12:
            break

    # Run EXPLAIN QUERY PLAN on canonical records table queries used during screening.
    query_plans: list[dict[str, Any]] = []
    sample_queries = [
        (
            "v11_fact_range_scan",
            "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
            ("wb_memory_fact", f"{owner['project_id']}:", f"{owner['project_id']};"),
        ),
        (
            "v10_entry_range_scan",
            "SELECT data FROM records WHERE kind='wb_business_memory_entry' AND id>=? AND id<?",
            (f"{owner['project_id']}:", f"{owner['project_id']};"),
        ),
        (
            "point_lookup_by_kind_and_id",
            "SELECT data FROM records WHERE kind=? AND id=?",
            ("wb_meeting", active_mid),
        ),
    ]
    with wb.store.read_transaction() as db:
        for label, sql, params in sample_queries:
            rows = db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            query_plans.append({
                "label": label,
                "sql": sql,
                "plan": [tuple(r) for r in rows],
            })
    _ = raw_examples
    return {
        "total_sql_statements_per_screen": sum(sql_counts.values()),
        "top_sql_templates": [
            {"sql_template": tpl, "count": cnt}
            for tpl, cnt in sql_counts.most_common(8)
        ],
        "explain_query_plans": query_plans,
        "top_python_hotspots": hotspots,
    }


def _benchmark_single_scale(meeting_count: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"vera-m24-{meeting_count}-") as tmp:
        root = Path(tmp).resolve()
        db_path = root / "state" / "workbench.sqlite3"
        settings_path = root / "state" / "providers.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)

        server = _BenchLoopbackServer(("127.0.0.1", 0), _FastSyntheticModelHandler)
        server.simulated_delay_sec = 0.0
        server_thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        server_thread.start()

        old_env = os.environ.copy()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            settings_path.write_text(
                json.dumps({
                    "model": {
                        "enabled": True,
                        "provider": "openai_compatible",
                        "name": "synthetic-m24-model",
                        "base_url": endpoint,
                        "api_key": "<synthetic-loopback>",
                    },
                    "search": {"enabled": False, "provider": "tavily", "base_url": "", "api_key": ""},
                }),
                encoding="utf-8",
            )
            os.environ["ZSJH_ALLOW_LOOPBACK_PROVIDER"] = "true"
            os.environ["ZSJH_LIVE_MODEL_ENDPOINT"] = endpoint
            os.environ["ZSJH_LIVE_MODEL_PROVIDER"] = "openai_compatible"
            os.environ["ZSJH_LIVE_MODEL_NAME"] = "synthetic-m24-model"
            os.environ["ZSJH_LIVE_MODEL_API_KEY"] = "<synthetic-loopback>"
            os.environ["ZSJH_WB_MODEL_APPROVED"] = "true"
            os.environ["ZSJH_WB_MODEL_REQUEST_LIMIT"] = "unlimited"
            os.environ["VERA_MEMORY_EVOLUTION_V2"] = "1"

            app = create_app(
                db_path,
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": settings_path,
                    "WORKBENCH_SPEECH_TOKEN": "YOUR_SYNTHETIC_SPEECH_TOKEN",
                    "WORKBENCH_CAPABILITIES": {
                        "minutes_v2": True,
                        "model_enabled": True,
                        "search_enabled": False,
                        "audio_enabled": True,
                        "memory_learning_quality_trial": True,
                    },
                },
            )
            wb = app.extensions["workbench"]
            store = wb.store
            ask = app.extensions["meeting_ask"]
            client = app.test_client()
            try:
                seed = store.seed(fixture=True)
                owner = seed["members"][0]
                owner_h = {"Authorization": f"Bearer {owner['token']}", "Origin": "http://localhost"}
                rid = ask.current_recipient()["recipient_id"]

                # Enable V3.1 unified cross_meeting_assist (F7).
                r_cfg = client.put(
                    "/live/v2/settings/business-memory",
                    headers=owner_h,
                    json={
                        "recipient_id": rid,
                        "enabled": True,
                        "realtime": True,
                        "history": True,
                        "artifact_contract": 1,
                        "learn_future": True,
                        "allow_history_questions": True,
                        "cross_meeting_assist": True,
                    },
                )
                assert r_cfg.status_code == 200, r_cfg.get_data(as_text=True)

                t_seed_0 = time.perf_counter()
                _seed_synthetic_corpus(wb, owner, rid, meeting_count)
                seed_elapsed_ms = round((time.perf_counter() - t_seed_0) * 1000.0, 2)

                # --------------------------------------------------------------
                # 1. Paired Startup Increment Latency (p95 <= 50 ms)
                # --------------------------------------------------------------
                base_start_ms: list[float] = []
                cand_start_ms: list[float] = []
                paired_deltas_ms: list[float] = []
                perms = MeetingPermissions(model=True, model_recipient=rid)
                created_startup_mids: list[str] = []

                for p_idx in range(25):
                    os.environ["VERA_MEMORY_EVOLUTION_V2"] = "0"
                    t0 = time.perf_counter()
                    m_base = wb.create(
                        owner,
                        NewMeeting(title=f"常规启动对照-{p_idx}", data_scope="synthetic", permissions=perms),
                        require_recipient=True,
                    )
                    t_base = (time.perf_counter() - t0) * 1000.0
                    created_startup_mids.append(m_base["id"])

                    os.environ["VERA_MEMORY_EVOLUTION_V2"] = "1"
                    t1 = time.perf_counter()
                    m_cand = wb.create(
                        owner,
                        NewMeeting(title=f"星桥启动实测-{p_idx}", data_scope="synthetic", permissions=perms),
                        require_recipient=True,
                    )
                    t_cand = (time.perf_counter() - t1) * 1000.0
                    created_startup_mids.append(m_cand["id"])

                    base_start_ms.append(t_base)
                    cand_start_ms.append(t_cand)
                    paired_deltas_ms.append(t_cand - t_base)

                # End temporary startup probe meetings so only our target live meeting stays active.
                with store.transaction() as db:
                    for smid in created_startup_mids:
                        mdoc = store._get(db, "wb_meeting", smid)
                        mdoc.update(state="ended", ended_at=time.time(), summary={"state": "local_only"})
                        store._put(db, "wb_meeting", smid, mdoc)

                # --------------------------------------------------------------
                # 2. Warm Valid Cache Read (< 10 ms) & Warm Pre-Meeting Summary (<= 1,000 ms)
                # --------------------------------------------------------------
                wb.business_memory.settings(owner, rid)  # warm cache
                cache_read_samples: list[float] = []
                for _ in range(40):
                    t0 = time.perf_counter()
                    wb.business_memory.settings(owner, rid)
                    cache_read_samples.append((time.perf_counter() - t0) * 1000.0)

                active_mid = wb.create(
                    owner,
                    NewMeeting(title="星桥生产排期跟进会", data_scope="synthetic", permissions=perms),
                    require_recipient=True,
                )["id"]
                # Warm once, then collect 30 warm pre-meeting summary continuity reads.
                first_cont = wb.business_memory.meeting_continuity(owner, active_mid)
                summary_samples: list[float] = []
                for _ in range(30):
                    t0 = time.perf_counter()
                    cont = wb.business_memory.meeting_continuity(owner, active_mid)
                    summary_samples.append((time.perf_counter() - t0) * 1000.0)

                # --------------------------------------------------------------
                # 3. `screen_in_meeting_candidates` Local Coarse Screening (p95 <= 15 ms)
                # --------------------------------------------------------------
                probe_utterances = [
                    "大家早上好，先同步一下本周常规进度。",
                    "星桥服务器生产环境目前保持 3 台服务器与扩容位。",
                    "星桥服务器生产环境还是按 2 台服务器排期吧。",
                    "新桥线上机器扩容下周再看。",
                    "蓝鲸项目生产环境网关按 2 台服务器准备。",
                ]
                coarse_samples_ms: list[float] = []
                for i in range(40):
                    u_txt = probe_utterances[i % len(probe_utterances)]
                    segs = [{"segment_id": f"sc-{i}", "revision": 1, "event_seq": i + 1, "text": u_txt}]
                    t0 = time.perf_counter()
                    wb.business_memory.screen_in_meeting_candidates(owner, active_mid, segs, rid)
                    coarse_samples_ms.append((time.perf_counter() - t0) * 1000.0)

                # Concurrent write-contention screening (15 samples while writer appends utterances to a second meeting)
                writer_mid = wb.create(
                    owner,
                    NewMeeting(title="并发录音写入会话", data_scope="synthetic", permissions=perms),
                    require_recipient=True,
                )["id"]
                stop_writer = threading.Event()

                def _bg_writer() -> None:
                    w_seq = 0
                    while not stop_writer.is_set():
                        w_seq += 1
                        try:
                            wb.utterance(
                                owner,
                                writer_mid,
                                Utterance(segment_id=f"bg-{w_seq}", text=f"并发写入转写片段 {w_seq}。"),
                            )
                        except Exception:
                            pass
                        time.sleep(0.002)

                w_thread = threading.Thread(target=_bg_writer, daemon=True)
                w_thread.start()
                contention_samples_ms: list[float] = []
                try:
                    for i in range(15):
                        u_txt = probe_utterances[i % len(probe_utterances)]
                        segs = [{"segment_id": f"cw-{i}", "revision": 1, "event_seq": 100 + i, "text": u_txt}]
                        t0 = time.perf_counter()
                        wb.business_memory.screen_in_meeting_candidates(owner, active_mid, segs, rid)
                        contention_samples_ms.append((time.perf_counter() - t0) * 1000.0)
                finally:
                    stop_writer.set()
                    w_thread.join(timeout=2.0)

                all_coarse_ms = [*coarse_samples_ms, *contention_samples_ms]
                diagnostics = (
                    _profile_coarse_screen_diagnostics(wb, owner, active_mid, rid)
                    if (meeting_count >= 1000 or (_p95(all_coarse_ms) or 0.0) > 15.0)
                    else None
                )

                # End writer_mid & active_mid before idle-lock & T0-T7 tests.
                wb.control(owner, writer_mid, "end")
                wb.control(owner, active_mid, "end")

                # --------------------------------------------------------------
                # 4. Idle Background Runtime Write-Lock Wakeups (target 0 / min)
                # --------------------------------------------------------------
                # Ensure all setup/seed queues are empty so runtime is measured in genuine idle steady state.
                with store.transaction() as db:
                    db.execute(
                        "DELETE FROM records WHERE kind IN ('wb_memory_fact_job', 'wb_business_memory_job', 'wb_minutes_page')"
                    )
                    for row_id, raw_m in db.execute(
                        "SELECT id, data FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.summary.state')!='local_only'"
                    ).fetchall():
                        m_obj = json.loads(raw_m)
                        m_obj["summary"] = {"state": "local_only"}
                        m_obj["coordinator_state"] = "idle"
                        store._put(db, "wb_meeting", row_id, m_obj)

                idle_rt = WorkbenchRuntime(wb)
                write_tx_count = 0
                orig_tx = store.transaction

                from contextlib import contextmanager

                @contextmanager
                def counting_write_tx(*args: Any, **kwargs: Any):
                    nonlocal write_tx_count
                    write_tx_count += 1
                    with orig_tx(*args, **kwargs) as db:
                        yield db

                idle_window_sec = 4.0
                try:
                    idle_rt.start()
                    time.sleep(0.4)  # allow startup recovery tick to settle
                    store.transaction = counting_write_tx
                    write_tx_count = 0
                    t_idle_0 = time.perf_counter()
                    time.sleep(idle_window_sec)
                    actual_idle_sec = time.perf_counter() - t_idle_0
                finally:
                    store.transaction = orig_tx
                    idle_rt.close()

                idle_locks_per_min = round((write_tx_count / actual_idle_sec) * 60.0, 3)

                # --------------------------------------------------------------
                # 5. Real Paired T0-T7 End-to-End Reminder Latency Budget
                # --------------------------------------------------------------
                clk = _ControllableClock(50_000.0)
                rt = WorkbenchRuntime(wb, clock=clk)
                actor = rt.principals()[0]
                t6_minus_t0_s: list[float] = []
                t6_minus_t1_s: list[float] = []
                t6_minus_t3_s: list[float] = []
                should_remind_total = 0
                arrived_3s = 0
                arrived_5s = 0
                arrived_6s = 0
                dropped_late_count = 0
                self_corrected_zero_flash = 0
                e2e_tested = meeting_count > 0

                try:
                    if e2e_tested:
                        # 20 actionable conflict events + 2 two-second self-corrections + 1 late model drop past T7
                        for ev_idx in range(20):
                            codename = SYNTHETIC_CODENAMES[ev_idx % min(10, len(SYNTHETIC_CODENAMES))]
                            ev_mid = wb.create(
                                owner,
                                NewMeeting(title=f"{codename}实时核对-{ev_idx}", data_scope="synthetic", permissions=perms),
                                require_recipient=True,
                            )["id"]
                            t0_mono = clk.now
                            asr_final_lag = 0.35 + (ev_idx % 5) * 0.10  # 0.35s .. 0.75s realistic ASR finalization
                            clk.advance(asr_final_lag)
                            t1_mono = clk.now

                            u_conflict = f"{codename}服务器生产环境还是按 1 台服务器排期吧。"
                            wb.utterance(owner, ev_mid, Utterance(segment_id="e1", text=u_conflict))

                            w0 = time.perf_counter()
                            scr = wb.business_memory.screen_in_meeting_candidates(
                                actor,
                                ev_mid,
                                [{
                                    "segment_id": "e1",
                                    "revision": 1,
                                    "event_seq": 1,
                                    "text": u_conflict,
                                    "t0_monotonic": t0_mono,
                                    "t1_monotonic": t1_mono,
                                }],
                                rid,
                            )
                            w_screen = time.perf_counter() - w0
                            clk.advance(w_screen)

                            rt.reminder_coordinator.ingest_screened_turn(
                                ev_mid,
                                [{
                                    "segment_id": "e1",
                                    "revision": 1,
                                    "event_seq": 1,
                                    "text": u_conflict,
                                    "t0_monotonic": t0_mono,
                                    "t1_monotonic": t1_mono,
                                }],
                                scr,
                                t0_monotonic=t0_mono,
                                t1_monotonic=t1_mono,
                                screen_elapsed_ms=w_screen * 1000.0,
                            )
                            due = rt.reminder_coordinator.next_due_monotonic(ev_mid)
                            should_remind_total += 1
                            if due is not None and due > clk.now:
                                clk.advance(due - clk.now)
                            t3_mono = clk.now

                            def _real_publish(m_pub: str, payload: dict[str, Any]) -> Any:
                                wp0 = time.perf_counter()
                                res_pub = wb.business_memory.publish_in_meeting_reminder(actor, m_pub, payload)
                                clk.advance(time.perf_counter() - wp0)
                                return res_pub

                            def _real_refine(pending_cand: Any) -> Any:
                                wr0 = time.perf_counter()
                                res_ref = rt.model.adjudicate_in_meeting_reminder(
                                    [{"id": 1, "text": u_conflict}],
                                    pending_cand.minimal_facts,
                                    conversation_id=pending_cand.meeting_id,
                                )
                                clk.advance(time.perf_counter() - wr0)
                                return res_ref

                            drained = rt.reminder_coordinator.drain_due(
                                publish_fn=_real_publish,
                                refine_fn=_real_refine,
                            )
                            pub_evs = [e for e in drained if e.outcome == "published" and e.t6_monotonic is not None]
                            if pub_evs:
                                rec = pub_evs[0]
                                d_t0 = float(rec.t6_monotonic) - float(rec.t0_monotonic)
                                d_t1 = float(rec.t6_monotonic) - float(rec.t1_monotonic)
                                d_t3 = float(rec.t6_monotonic) - float(rec.t3_monotonic or t3_mono)
                                t6_minus_t0_s.append(d_t0)
                                t6_minus_t1_s.append(d_t1)
                                t6_minus_t3_s.append(d_t3)
                                if d_t0 <= 3.0:
                                    arrived_3s += 1
                                if d_t0 <= 5.0:
                                    arrived_5s += 1
                                if d_t0 <= 6.0:
                                    arrived_6s += 1
                            wb.control(owner, ev_mid, "end")

                        # 2 explicit 2-second self-correction trials (M11: 0 flash!)
                        for sc_idx in range(2):
                            sc_mid = wb.create(
                                owner,
                                NewMeeting(title=f"星桥自纠核对-{sc_idx}", data_scope="synthetic", permissions=perms),
                                require_recipient=True,
                            )["id"]
                            t0_sc = clk.now
                            clk.advance(0.4)
                            t1_sc = clk.now
                            u1 = "星桥服务器生产环境按 1 台服务器排期。"
                            scr1 = wb.business_memory.screen_in_meeting_candidates(
                                actor, sc_mid, [{"segment_id": "s1", "revision": 1, "event_seq": 1, "text": u1}], rid
                            )
                            rt.reminder_coordinator.ingest_screened_turn(
                                sc_mid,
                                [{"segment_id": "s1", "revision": 1, "event_seq": 1, "text": u1, "t0_monotonic": t0_sc, "t1_monotonic": t1_sc}],
                                scr1,
                                t0_monotonic=t0_sc,
                                t1_monotonic=t1_sc,
                            )
                            clk.advance(1.4)  # within 2.0s self-correction window
                            u2 = "等一下我说错了，我说的是测试环境。"
                            rt.reminder_coordinator.ingest_screened_turn(
                                sc_mid,
                                [{"segment_id": "s2", "revision": 1, "event_seq": 2, "text": u2, "t0_monotonic": clk.now - 0.1, "t1_monotonic": clk.now}],
                                {"authorized_local": True, "authorized_model": True, "auth_epoch": 1, "initiative_id": "星桥", "candidates": []},
                            )
                            clk.advance(4.0)
                            rt.reminder_coordinator.drain_due(
                                publish_fn=lambda m_p, pay: wb.business_memory.publish_in_meeting_reminder(actor, m_p, pay)
                            )
                            if not wb.business_memory.meeting_continuity(owner, sc_mid)["active_reminders"]:
                                self_corrected_zero_flash += 1
                            wb.control(owner, sc_mid, "end")

                        # 1 late-budget drop trial (topic ended T7 before T6 -> dropped and honestly counted as miss!)
                        late_mid = wb.create(
                            owner,
                            NewMeeting(title="海燕超时丢弃核对", data_scope="synthetic", permissions=perms),
                            require_recipient=True,
                        )["id"]
                        t0_l = clk.now
                        clk.advance(0.5)
                        t1_l = clk.now
                        u_l = "海燕服务器生产环境按 1 台服务器排期。"
                        scr_l = wb.business_memory.screen_in_meeting_candidates(
                            actor, late_mid, [{"segment_id": "s1", "revision": 1, "event_seq": 1, "text": u_l}], rid
                        )
                        rt.reminder_coordinator.ingest_screened_turn(
                            late_mid,
                            [{"segment_id": "s1", "revision": 1, "event_seq": 1, "text": u_l, "t0_monotonic": t0_l, "t1_monotonic": t1_l}],
                            scr_l,
                            t0_monotonic=t0_l,
                            t1_monotonic=t1_l,
                        )
                        should_remind_total += 1
                        rt.reminder_coordinator.mark_topic_ended(late_mid, t7_monotonic=t1_l + 1.5)
                        clk.advance(3.5)
                        drained_late = rt.reminder_coordinator.drain_due(
                            publish_fn=lambda m_p, pay: wb.business_memory.publish_in_meeting_reminder(actor, m_p, pay)
                        )
                        if any(e.outcome in {"dropped_topic_switched", "dropped_late_budget"} for e in drained_late):
                            dropped_late_count += 1
                        wb.control(owner, late_mid, "end")
                finally:
                    rt.close()

                # --------------------------------------------------------------
                # 6. Footprint & Budget Verdict Assembly
                # --------------------------------------------------------------
                footprint = _sqlite_footprint_mb(db_path)
                rss_mb = _peak_rss_mb()

                startup_p95 = _p95(paired_deltas_ms) or 0.0
                cache_p95 = _p95(cache_read_samples) or 0.0
                summary_p95 = _p95(summary_samples) or 0.0
                coarse_p95 = _p95(all_coarse_ms) or 0.0
                t6_t0_p95 = _p95(t6_minus_t0_s)
                t6_t1_p95 = _p95(t6_minus_t1_s)
                t6_t3_p95 = _p95(t6_minus_t3_s)

                return {
                    "scale_meetings": meeting_count,
                    "seed_elapsed_ms": seed_elapsed_ms,
                    "budgets": {
                        "startup_increment_ms": {
                            "target": "p95 <= 50.0 ms",
                            "status": "Passed" if startup_p95 <= 50.0 else "Failed",
                            "paired_delta_p50_ms": _quantile(paired_deltas_ms, 0.50),
                            "paired_delta_p95_ms": startup_p95,
                            "baseline_p95_ms": _p95(base_start_ms),
                            "candidate_p95_ms": _p95(cand_start_ms),
                            "pairs": len(paired_deltas_ms),
                        },
                        "valid_cache_read_ms": {
                            "target": "p95 < 10.0 ms",
                            "status": "Passed" if cache_p95 < 10.0 else "Failed",
                            "p50_ms": _quantile(cache_read_samples, 0.50),
                            "p95_ms": cache_p95,
                            "max_ms": round(max(cache_read_samples), 4),
                            "samples": len(cache_read_samples),
                        },
                        "warm_pre_meeting_summary_ms": {
                            "target": "p95 <= 1000.0 ms",
                            "status": "Passed" if summary_p95 <= 1000.0 else "Failed",
                            "p50_ms": _quantile(summary_samples, 0.50),
                            "p95_ms": summary_p95,
                            "max_ms": round(max(summary_samples), 4),
                            "summary_lines_returned": len((first_cont.get("pre_meeting_summary") or {}).get("lines", [])),
                            "samples": len(summary_samples),
                        },
                        "coarse_screen_in_meeting_ms": {
                            "target": "p95 <= 15.0 ms",
                            "status": "Passed" if coarse_p95 <= 15.0 else "Failed",
                            "p50_ms": _quantile(all_coarse_ms, 0.50),
                            "p95_ms": coarse_p95,
                            "readonly_p95_ms": _p95(coarse_samples_ms),
                            "write_contention_p95_ms": _p95(contention_samples_ms),
                            "max_ms": round(max(all_coarse_ms), 4),
                            "samples": len(all_coarse_ms),
                        },
                        "end_to_end_t0_t7_sec": (
                            {
                                "target": "T6-T0 p95 <= 6.0 s, T6-T1 p95 <= 5.0 s, T6-T3 p95 <= 6.0 s",
                                "status": "Untested",
                                "note": "0-meeting empty DB has no active cross-meeting facts to trigger reminders",
                            }
                            if not e2e_tested
                            else {
                                "target": "T6-T0 p95 <= 6.0 s, T6-T1 p95 <= 5.0 s, T6-T3 p95 <= 6.0 s",
                                "status": (
                                    "Passed"
                                    if (
                                        t6_t0_p95 is not None
                                        and t6_t0_p95 <= 6.0
                                        and (t6_t1_p95 or 0.0) <= 5.0
                                        and (t6_t3_p95 or 0.0) <= 6.0
                                    )
                                    else "Failed"
                                ),
                                "t6_minus_t0_p50_sec": _quantile(t6_minus_t0_s, 0.50),
                                "t6_minus_t0_p95_sec": t6_t0_p95,
                                "t6_minus_t1_p95_sec": t6_t1_p95,
                                "t6_minus_t3_p95_sec": t6_t3_p95,
                                "displayed_samples": len(t6_minus_t0_s),
                                "should_remind_events_total": should_remind_total,
                                "arrival_within_3s_rate": round(arrived_3s / should_remind_total, 4),
                                "arrival_within_5s_rate": round(arrived_5s / should_remind_total, 4),
                                "arrival_within_6s_rate": round(arrived_6s / should_remind_total, 4),
                                "dropped_past_deadline_or_topic_end": dropped_late_count,
                                "missed_events": should_remind_total - len(t6_minus_t0_s),
                                "two_sec_self_correction_zero_flash_passed": f"{self_corrected_zero_flash}/2",
                            }
                        ),
                        "idle_write_locks_per_min": {
                            "target": "0 / min",
                            "status": "Passed" if write_tx_count == 0 else "Failed",
                            "observed_write_locks": write_tx_count,
                            "observation_seconds": round(actual_idle_sec, 2),
                            "write_locks_per_min": idle_locks_per_min,
                        },
                        "qwen_local_asr_eos_p90": {
                            "target": "p90 <= 1.0 s & non-regression vs baseline",
                            "status": "Untested",
                            "note": "Untested (real MLX audio hardware benchmark deferred to isolated test-app phase per 24 GB memory mutual exclusion)",
                        },
                    },
                    "resources": {
                        "peak_rss_mb": rss_mb,
                        **footprint,
                    },
                    "sql_and_hotspot_diagnostics": diagnostics,
                }
            finally:
                ask.close()
                store.close()
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            server.shutdown()
            server.server_close()


def run_m24_benchmark(scales: tuple[int, ...] = (0, 200, 1000)) -> dict[str, Any]:
    scale_reports = [_benchmark_single_scale(n) for n in scales]
    failed_items: list[dict[str, Any]] = []
    for rep in scale_reports:
        for metric_name, metric_body in rep["budgets"].items():
            if metric_body.get("status") == "Failed":
                failed_items.append({
                    "scale_meetings": rep["scale_meetings"],
                    "metric": metric_name,
                    "observed_p95": (
                        metric_body.get("p95_ms")
                        or metric_body.get("paired_delta_p95_ms")
                        or metric_body.get("t6_minus_t0_p95_sec")
                        or metric_body.get("write_locks_per_min")
                    ),
                    "target": metric_body.get("target"),
                })

    try:
        git_head = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(Path(__file__).resolve().parents[1]),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip() or "unknown"
    except Exception:
        git_head = "unknown"

    return {
        "schema_version": "memory_v31_m24_benchmark.v1",
        "git_head": git_head,
        "platform": sys.platform,
        "overall_measured_budgets_status": "Passed" if not failed_items else "Failed",
        "failed_budgets": failed_items,
        "untested_budgets": ["qwen_local_asr_eos_p90"],
        "scales": scale_reports,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scales",
        type=int,
        nargs="+",
        default=[0, 200, 1000],
        help="Meeting counts to benchmark (default: 0 200 1000)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON benchmark report",
    )
    args = parser.parse_args(argv)
    report = run_m24_benchmark(tuple(args.scales))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
