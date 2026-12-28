"""Adversarial concurrency, parity, and 4-harsh-conditions test suite for R7-PR-4.

Covers:
- live/minutes_pipeline.py (Minutes v2 parallel Stage 1/2/3 + threads + RateLimitGate)
- live/workbench_runtime.py (v1 TextModel.summarize map-reduce parallelism, thread-local
  summary_ctx, concurrent in_flight_dispatches accounting, SUMMARY_MODEL_SLOTS)
- live/minutes_budget.py (ContextVar ACTIVE propagation + lock-protected Meter)

All fixtures are strictly synthetic and anonymized. Zero external network calls.
"""

from __future__ import annotations

import contextvars
import http.server
import json
import os
import random
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from live import minutes_budget as fee
from live.failure_diagnostics import RequestOutcomeUnknown
from live.minutes_pipeline import (
    DEFAULT_MINUTES_MAX_WORKERS,
    MAX_MINUTES_WORKERS,
    MINUTES_MAX_WORKERS_ENV,
    IncompleteSlice,
    ScanPage,
    ThreadMatches,
    VerdictPage,
    _RateLimitGate,
    batches,
    catalog,
    generate,
    parallel_map_ordered,
    resolve_max_workers,
    threads,
)
from live.model_budget import ModelBudget
from live.model_transport import ModelRequestError
from live.output_validation import OutputValidationError
from live.provider_settings import ModelService
from live.store import LiveError
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import (
    BACKGROUND_MODEL_SLOTS,
    MODEL_SLOTS,
    SUMMARY_ROLE,
    OutcomeUnknown,
    TextModel,
    WorkbenchRuntime,
)
from tests.loopback_http import LoopbackThreadingHTTPServer
from tests.workbench_search_fixture import create_app


def _synthetic_v2_segments(target_pages: int = 8):
    segs = []
    for i in range(target_pages * 26):
        text = (
            f"合成发言编号{i:04d}：讨论第{i % 9}号议题的交付物和节点安排，"
            f"确定阶段{i % 4}在周五前完成核对并确认范围边界与验收要求。"
            + "记录原始发言用于离线核验，不含任何真实会议资料。" * 2
        )
        segs.append(
            {
                "id": f"syn-seg-{i:04d}",
                "revision": 1,
                "text": text,
                "source": "microphone" if i % 2 == 0 else "system",
                "capture_epoch": "ep-1",
                "audio_start_ms": i * 20000,
                "audio_end_ms": i * 20000 + 18000,
            }
        )
    cat = catalog(segs)
    pgs = list(batches(cat))
    while len(pgs) > target_pages:
        segs.pop()
        cat = catalog(segs)
        pgs = list(batches(cat))
    return segs, cat, pgs


def _synthetic_v1_segments(target_chunks: int = 12):
    return [
        {
            "id": f"syn-v1-{i:03d}",
            "revision": 1,
            "text": f"合成议题{i:03d}核对。" + ("整理交付物、范围条件与后续安排。" * 1050),
        }
        for i in range(target_chunks)
    ]


def _make_rich_v2_model(pgs, *, delay_fn=None, fail_hook=None, track=None):
    """Synthetic deterministic v2 model covering claims, conflicting variants, roles, and threads."""
    page_first_span = {p[0]: idx for idx, p in enumerate(pgs)}
    lock = threading.Lock()

    def structured(system, data, contract, validate, **kwargs):
        if track is not None:
            with lock:
                track["calls"] += 1
                track["in_flight"] += 1
                track["max_in_flight"] = max(track["max_in_flight"], track["in_flight"])
                track["threads"].add(threading.get_ident())
        try:
            if fail_hook is not None:
                fail_hook(contract, data)
            if delay_fn is not None:
                d = delay_fn(contract, data)
                if d > 0:
                    time.sleep(d)

            if contract is ScanPage:
                spans = [s["span"] for s in data["segments"]]
                p_idx = page_first_span.get(spans[0], 0)
                claims = []
                if data["pass"] == "extract":
                    for j in range(min(4, len(data["segments"]))):
                        seg = data["segments"][j]
                        q = seg["text"][:18]
                        kind = "action" if j == 0 else ("decision" if j == 1 else "discussion")
                        is_linked = (p_idx == len(pgs) - 1 and j == 0) or (
                            p_idx == len(pgs) - 2 and j == 0
                        )
                        fields = []
                        if kind == "action":
                            fields.append(
                                {
                                    "field": "deliverable",
                                    "value": "交付物",
                                    "refs": [{"span": seg["span"], "quote": seg["text"]}],
                                }
                            )
                            fields.append(
                                {
                                    "field": "due",
                                    "value": "周五前",
                                    "refs": [{"span": seg["span"], "quote": seg["text"]}],
                                }
                            )
                        claims.append(
                            {
                                "kind": kind,
                                "text": f"合成事项-p{p_idx}-j{j}",
                                "topic": f"议题-{j}",
                                "state": "assigned" if kind == "action" else "stated",
                                "refs": [{"span": seg["span"], "quote": q}],
                                "fields": fields,
                                "linkage": "correction" if is_linked else "independent",
                            }
                        )
                elif data["pass"] == "review" and p_idx % 2 == 0:
                    # Emit an extra review-pass finding on even pages to test pass-order dedup
                    seg = data["segments"][-1]
                    claims.append(
                        {
                            "kind": "question",
                            "text": f"复核补充问题-p{p_idx}",
                            "topic": "复核补充",
                            "state": "stated",
                            "refs": [{"span": seg["span"], "quote": seg["text"][:16]}],
                            "fields": [],
                        }
                    )
                return validate(contract.model_validate({"coverage": spans, "claims": claims}))

            if contract is VerdictPage:
                verdicts = [
                    {
                        "candidate": c["candidate"],
                        "disposition": "retain",
                        "supported_fields": [f["field"] for f in c.get("fields", [])],
                        "supported_text": c["text"],
                        "verified_state": c["state"],
                        "evidence": c["refs"],
                    }
                    for c in data["candidates"]
                ]
                return validate(contract.model_validate({"verdicts": verdicts}))

            if contract is ThreadMatches:
                edges = []
                # Match first earlier item on the first group to exercise predecessor mutations
                first_earlier = data["earlier"][0]
                if first_earlier["raw_ids"][0] == 1:
                    src_by_span = {s["span"]: s["text"] for s in data["sources"]}
                    old_span = first_earlier["raw_ids"][0]
                    new_span = data["new"]["raw_ids"][0]
                    edges.append(
                        {
                            "item": first_earlier["item"],
                            "relation": "correction",
                            "proof": [
                                {"span": old_span, "quote": src_by_span[old_span][:12]},
                                {"span": new_span, "quote": src_by_span[new_span][:12]},
                            ],
                        }
                    )
                return validate(contract.model_validate({"edges": edges}))

            raise AssertionError(f"Unexpected contract: {contract}")
        finally:
            if track is not None:
                with lock:
                    track["in_flight"] -= 1

    return structured


class R7MinutesParallelTests(unittest.TestCase):
    def _claim_review(self, wb, owner, agent, mid):
        # The parallel transport is now reached through an explicit review.
        generation = wb.snapshot(owner, mid)["meeting"]["summary"]["generation"]
        wb.cancel_minutes(owner, mid, generation)
        wb.retry_summary(owner, mid, regenerate=True, v2=True)
        work = wb.summary_work(agent)
        self.assertTrue(work["minutes_v2_requested"])
        self.assertFalse(work["draft_only"])
        return work

    def test_throttled_correction_retries_only_the_correction_in_both_pipelines(self):
        for v2 in (False, True):
            with self.subTest(minutes_v2=v2):
                calls = []
                phase = threading.local()
                model = TextModel(None)
                self.addCleanup(model.close)

                def mark(label, *, correction):
                    phase.value = (label, correction)

                def reply(system, content, **kwargs):
                    first = (content.get("pass") == "extract" and content["segments"][0]["span"] == 1
                             if v2 else content.get("batch_index") == 1)
                    if first:
                        correction = "validation_feedback" in content
                        calls.append((correction, phase.value))
                        if not correction:
                            return {}
                        if len(calls) == 2:
                            raise ModelRequestError(429, code="rate_limit_exceeded")
                    if v2:
                        return {"coverage": [seg["span"] for seg in content["segments"]], "claims": []}
                    topics = ([{"text": "合成议题", "evidence_ids": [content["segments"][0]["evidence_id"]]}]
                              if "segments" in content else [note["topics"][0] for note in content["chunk_notes"]])
                    return {"overview": "合成会议概述。", "topics": topics, "actions": [],
                            "decisions": [], "open_questions": []}

                work = {
                    "meeting": {"id": "correction-retry", "title": "合成限流"},
                    "segments": _synthetic_v2_segments(2)[0] if v2 else _synthetic_v1_segments(2),
                    "minutes_v2_requested": v2, "max_workers": 2,
                    "rate_limit_base_delay": 0, "on_phase": mark,
                }
                with patch.object(model, "call", side_effect=reply):
                    result = model.summarize(work)
                self.assertEqual(calls, [(False, ("extract", False)), (True, ("extract", True)),
                                         (True, ("extract", True))])
                if v2:
                    self.assertEqual(result["coverage"]["requests"], 6)

    def test_cancellation_during_last_dispatch_check_prevents_the_send(self):
        for v2 in (False, True):
            with self.subTest(minutes_v2=v2):
                cancel = threading.Event()
                sent = []
                model = TextModel(None)
                self.addCleanup(model.close)

                def reply(system, content, *, before_dispatch, **kwargs):
                    before_dispatch()
                    sent.append(True)
                    raise AssertionError("cancelled request reached transport")

                with patch.object(model, "call", side_effect=reply), self.assertRaises(LiveError):
                    model.summarize({
                        "meeting": {"id": "cancel-dispatch", "title": "合成取消"},
                        "segments": _synthetic_v2_segments(1)[0] if v2 else _synthetic_v1_segments(1),
                        "minutes_v2_requested": v2, "max_workers": 1,
                        "cancel_event": cancel, "before_dispatch": cancel.set,
                    })
                self.assertEqual(sent, [])

    def test_last_serial_result_does_not_escape_cancellation(self):
        cancel = threading.Event()
        with self.assertRaises(LiveError):
            parallel_map_ordered([1], lambda _: cancel.set(), external_cancel=cancel)

    def test_overview_only_honors_cancellation_during_authorization(self):
        cancel = threading.Event()
        model = TextModel(None)
        self.addCleanup(model.close)

        def reply(system, content, *, before_dispatch, **kwargs):
            before_dispatch()
            raise AssertionError("cancelled overview reached transport")

        with patch.object(model, "call", side_effect=reply), self.assertRaises(LiveError):
            model.summarize({
                "meeting": {"id": "overview-only", "title": "合成概述"},
                "segments": _synthetic_v1_segments(1),
                "overview_draft": {"overview": "合成既有概述"},
                "cancel_event": cancel, "before_dispatch": cancel.set,
            })

    def test_retry_after_longer_than_thirty_seconds_is_not_shortened(self):
        gate = _RateLimitGate(2)
        self.assertEqual(gate.record_rate_limit(0, retry_after=90), 90)

    def test_first_wave_failure_does_not_prepare_all_remaining_comparisons(self):
        prepared = []
        first_wave = threading.Barrier(2)

        def comparisons():
            for index in range(1000):
                prepared.append(index)
                yield index

        def fail(index):
            first_wave.wait(timeout=3)
            if index == 1:
                raise OutcomeUnknown()
            raise fee.BudgetPause("合成额度暂停")

        with self.assertRaises(OutcomeUnknown):
            parallel_map_ordered(comparisons(), fail, max_workers=2)
        self.assertEqual(len(prepared), 2)

        prepared.clear()
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(LiveError):
            parallel_map_ordered(comparisons(), fail, max_workers=2, external_cancel=cancelled)
        self.assertEqual(prepared, [])

    # ------------------------------------------------------------------
    # 1. Exact deterministic parity (v2 & v1) under adversarial out-of-order delays
    # ------------------------------------------------------------------
    def test_v2_exact_output_parity_under_adversarial_delays(self):
        segs, _cat, pgs = _synthetic_v2_segments(target_pages=8)
        base_work = {"meeting": {"id": "m-parity-v2", "title": "合成一致性"}, "segments": segs}
        serial = generate(_make_rich_v2_model(pgs), {**base_work, "max_workers": 1})

        for workers, mode in (
            (4, "reverse"),
            (6, "reverse"),
            (8, "reverse"),
            (4, "random-42"),
            (6, "random-99"),
        ):
            with self.subTest(workers=workers, mode=mode):
                rng = random.Random(42 if mode == "random-42" else 99)
                rng_lock = threading.Lock()

                def delay_fn(contract, data):
                    if mode == "reverse":
                        if contract is ScanPage:
                            first_span = data["segments"][0]["span"]
                            return max(0.0, (len(segs) - first_span) / len(segs)) * 0.015
                        if contract is VerdictPage:
                            return 0.008 if data["candidates"][0]["topic"] == "议题-0" else 0.001
                        return 0.004
                    with rng_lock:
                        return rng.uniform(0.001, 0.012)

                track = {"calls": 0, "in_flight": 0, "max_in_flight": 0, "threads": set()}
                parallel = generate(
                    _make_rich_v2_model(pgs, delay_fn=delay_fn, track=track),
                    {**base_work, "max_workers": workers},
                )
                self.assertEqual(
                    json.dumps(parallel, ensure_ascii=False, sort_keys=True),
                    json.dumps(serial, ensure_ascii=False, sort_keys=True),
                )
                self.assertGreater(track["max_in_flight"], 1)
                self.assertLessEqual(track["max_in_flight"], workers)

    def test_v1_literal_source_ids_across_batches_with_punctuation_and_long_quotes(self):
        model = TextModel(None)
        self.addCleanup(model.close)
        # Exactly fill one batch, then emit two spans from a different revision.
        segments = [
            {"id": "first", "revision": 1, "text": "甲" * 17998},
            {"id": "legacy", "revision": 2, "text": "！？"},
            {"id": "tail", "revision": 3, "text": "_" * 159 + "Ⅷ乙"},
        ]
        work = {
            "meeting": {"id": "synthetic", "title": "合成原话"},
            "segments": segments,
            "follow_ups": [{"text": "核对末句", "source_refs": [{"segment_id": "tail", "revision": 3}]}],
        }

        def reply(_system, content, **kwargs):
            if content.get("batch_index") == 1:
                self.assertEqual(content["segments"][-1], {"evidence_id": 114, "text": "！？"})
                self.assertNotIn("follow_up_candidates", content)
                refs = [114]
            elif "segments" in content:
                self.assertEqual(content["follow_up_candidates"][0]["evidence_ranges"], [[115, 116]])
                self.assertEqual(content["segments"][-1], {"evidence_id": 116, "text": "乙"})
                refs = [116]
            else:
                self.assertEqual([q["evidence_id"] for q in content["source_quotes"]], [113, 114, 115, 116])
                refs = [116, 114]
            return {"overview": "合成概述", "topics": [{"text": "末句", "evidence_ids": refs}]}

        for workers in (1, 6):
            with patch.object(model, "call", new=reply):
                result = model.summarize({**work, "max_workers": workers})
            self.assertEqual(result["topics"][0]["source_refs"], [
                {"segment_id": "tail", "revision": 3, "quote": "乙"},
                {"segment_id": "legacy", "revision": 2, "quote": "！？"},
            ])

    def test_v1_exact_output_parity_under_adversarial_delays_and_retries(self):
        segs = _synthetic_v1_segments(target_chunks=14)
        base_work = {"meeting": {"id": "m-parity-v1", "title": "合成V1一致"}, "segments": segs}

        def make_v1_mock(*, reverse_delay=False, retry_batch=None, track=None):
            lock = threading.Lock()

            def call(system, content, **kwargs):
                if track is not None:
                    with lock:
                        track["calls"] += 1
                        track["in_flight"] += 1
                        track["max_in_flight"] = max(track["max_in_flight"], track["in_flight"])
                try:
                    if "segments" in content:
                        bi = content["batch_index"]
                        if reverse_delay:
                            time.sleep(max(0.0, (15 - bi) * 0.0015))
                        if retry_batch == bi and "validation_feedback" not in content:
                            # Trigger structured validation retry on a single batch mid-wave
                            return {
                                "overview": "无效引文",
                                "topics": [{"text": "错位", "evidence_ids": [999999]}],
                                "decisions": [],
                                "actions": [],
                                "open_questions": [],
                            }
                        eid = content["segments"][0]["evidence_id"]
                        return {
                            "overview": f"批次{bi}合成概述。",
                            "topics": [{"text": f"批次{bi}议题", "evidence_ids": [eid]}],
                            "decisions": [{"text": f"批次{bi}决定", "evidence_ids": [eid]}] if bi % 3 == 0 else [],
                            "actions": [],
                            "open_questions": [],
                        }
                    if reverse_delay:
                        time.sleep(0.004)
                    return {
                        "overview": "合并后的合成会议概述，涵盖各阶段讨论要点。",
                        "topics": [n["topics"][0] for n in content["chunk_notes"]][:16],
                        "decisions": [d for n in content["chunk_notes"] for d in n["decisions"]][:16],
                        "actions": [],
                        "open_questions": [],
                    }
                finally:
                    if track is not None:
                        with lock:
                            track["in_flight"] -= 1

            return call

        model_serial = TextModel(None)
        self.addCleanup(model_serial.close)
        with patch.object(model_serial, "call", side_effect=make_v1_mock(retry_batch=3)):
            serial = model_serial.summarize({**base_work, "max_workers": 1})

        for workers in (4, 6, 8):
            with self.subTest(workers=workers):
                track = {"calls": 0, "in_flight": 0, "max_in_flight": 0}
                model_par = TextModel(None)
                try:
                    with patch.object(
                        model_par,
                        "call",
                        side_effect=make_v1_mock(reverse_delay=True, retry_batch=3, track=track),
                    ):
                        parallel = model_par.summarize({**base_work, "max_workers": workers})
                finally:
                    model_par.close()
                self.assertEqual(parallel, serial)
                self.assertGreater(track["max_in_flight"], 1)
                self.assertLessEqual(track["max_in_flight"], workers)

    # ------------------------------------------------------------------
    # 2. ContextVar (minutes_budget.ACTIVE) propagation & thread-safe Meter accounting
    # ------------------------------------------------------------------
    def test_contextvars_active_meter_propagated_to_all_workers_without_aliasing(self):
        custom_var = contextvars.ContextVar("r7_test_var", default=None)
        sentinel_meter = object()

        for workers in (1, 2, 4, 6):
            with self.subTest(workers=workers):
                tok = custom_var.set("parent-scope-token")
                try:
                    with fee.use(sentinel_meter):
                        def worker(i):
                            time.sleep(0.002)
                            seen_meter = fee.ACTIVE.get()
                            seen_custom = custom_var.get()
                            # Mutate inside worker context — must never bleed into siblings or parent
                            custom_var.set(f"worker-{i}")
                            return (i, seen_meter is sentinel_meter, seen_custom)

                        out = parallel_map_ordered(range(12), worker, max_workers=workers)
                finally:
                    custom_var.reset(tok)
                self.assertEqual(out, [(i, True, "parent-scope-token") for i in range(12)])
                self.assertIsNone(fee.ACTIVE.get())

    def test_meter_100_concurrent_increments_zero_lost_updates_and_strict_cap_pause(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp)
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {
                        "minutes_v2": True,
                        "model_enabled": True,
                        "model_request_limit": None,
                    },
                },
            )
            wb = app.extensions["workbench"]
            resources.callback(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]
            mid = wb.create(owner, NewMeeting(title="并发计费验证", data_scope="synthetic"))["id"]
            wb.utterance(owner, mid, Utterance(text="核对并发预算账本无丢账。", segment_id="s1"))
            wb.control(owner, mid, "end")

            client = app.test_client()
            h = {"Authorization": "Bearer fixture-owner-0"}
            base = f"/live/v2/meetings/{mid}"
            cur = client.get(base + "/minutes/budget", headers=h).json
            # Price: 1 CNY / 1M input, 2 CNY / 1M output -> 1000 in + 500 out = 0.002 CNY/call
            resp = client.put(
                base + "/minutes/budget",
                headers=h,
                json=dict(
                    expected_revision=cur["revision"],
                    currency="CNY",
                    limit="100",
                    input_per_million="1",
                    output_per_million="2",
                ),
            )
            self.assertEqual(resp.status_code, 200)
            work = wb.summary_work(agent)
            self.assertIsNotNone(work)
            meter = fee.Meter(wb, agent, work)
            model_cfg = wb.provider_settings.current.model
            payload = model_cfg.payload("s", "c", summary=True)

            # 100 concurrent reserve + settle operations across 12 workers
            def charge_one(_idx):
                ticket = meter.reserve(model_cfg, payload)
                meter.settle(ticket, {"prompt_tokens": 1000, "completion_tokens": 500})
                return ticket[0]

            rids = parallel_map_ordered(range(100), charge_one, max_workers=12)
            self.assertEqual(len(set(rids)), 100)
            budget_after = client.get(base + "/minutes/budget", headers=h).json
            self.assertEqual(budget_after["attempts"], 100)
            self.assertEqual(budget_after["usage_cost"], "0.2")
            self.assertEqual(budget_after["uncertain_hold"], "0")
            self.assertEqual(budget_after["unpriced_calls"], 0)

            # Now test strict cap enforcement under 8 concurrent workers: cap allows at most 3 more holds
            # Each hold reserves bound_in + bound_out -> set cap = used (0.2) + 3 * one_hold + epsilon
            bound_in = len(json.dumps(payload, ensure_ascii=False).encode("utf8")) + 256
            bound_out = payload[model_cfg.output_token_parameter]
            per_hold_micro = fee.amount(bound_in, bound_out, (1_000_000, 2_000_000))
            tight_cap = fee.shown(200_000 + per_hold_micro * 3)
            cur2 = client.get(base + "/minutes/budget", headers=h).json
            resp2 = client.put(
                base + "/minutes/budget",
                headers=h,
                json=dict(
                    expected_revision=cur2["revision"],
                    currency="CNY",
                    limit=tight_cap,
                    input_per_million="1",
                    output_per_million="2",
                ),
            )
            self.assertEqual(resp2.status_code, 200)

            reserved_ok = []
            paused_count = []
            c_lock = threading.Lock()
            start_barrier = threading.Barrier(8)

            def race_reserve(_i):
                start_barrier.wait(timeout=3)
                try:
                    t = meter.reserve(model_cfg, payload)
                    with c_lock:
                        reserved_ok.append(t)
                except fee.BudgetPause:
                    with c_lock:
                        paused_count.append(1)

            parallel_map_ordered(range(8), race_reserve, max_workers=8)
            self.assertEqual(len(reserved_ok), 3)
            self.assertEqual(len(paused_count), 5)

    # ------------------------------------------------------------------
    # 3. summary_ctx thread-local isolation & in_flight_dispatches race safety
    # ------------------------------------------------------------------
    def test_summary_ctx_thread_local_isolation_under_concurrent_corrections(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp)
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True},
                },
            )
            wb = app.extensions["workbench"]
            resources.callback(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]
            mid = wb.create(
                owner,
                NewMeeting(title="并发上下文隔离", data_scope="synthetic", permissions=MeetingPermissions(model=True)),
            )["id"]
            for i in range(16):
                wb.utterance(owner, mid, Utterance(text=f"合成内容{i}。" * 650, segment_id=f"s{i}"))
            wb.control(owner, mid, "end")
            work = wb.summary_work(agent)
            self.assertIsNotNone(work)

            observed = []
            obs_lock = threading.Lock()
            orig_check = wb.check_summary_work

            def spy_check(principal, w, **kw):
                if kw.get("dispatch") == "unknown":
                    with obs_lock:
                        observed.append(
                            (threading.get_ident(), kw.get("request_phase"), kw.get("is_correction"))
                        )
                return orig_check(principal, w, **kw)

            barrier = threading.Barrier(2)
            batch2_failed_once = threading.Event()
            model = TextModel(None)
            resources.callback(model.close)

            def fake_call(system, content, **kwargs):
                before_dispatch = kwargs.get("before_dispatch")
                if "segments" in content:
                    bi = content["batch_index"]
                    if bi == 2 and "validation_feedback" not in content:
                        if before_dispatch:
                            before_dispatch()
                        batch2_failed_once.set()
                        return {
                            "overview": "需要修正",
                            "topics": [{"text": "坏引用", "evidence_ids": [999999]}],
                            "decisions": [],
                            "actions": [],
                            "open_questions": [],
                        }
                    if bi == 2 and "validation_feedback" in content:
                        # Sync correction attempt on thread A with normal attempt on thread B
                        try:
                            barrier.wait(timeout=2)
                        except threading.BrokenBarrierError:
                            pass
                        if before_dispatch:
                            before_dispatch()
                    elif bi == 3:
                        batch2_failed_once.wait(timeout=2)
                        try:
                            barrier.wait(timeout=2)
                        except threading.BrokenBarrierError:
                            pass
                        if before_dispatch:
                            before_dispatch()
                    else:
                        if before_dispatch:
                            before_dispatch()
                    eid = content["segments"][0]["evidence_id"]
                    return {
                        "overview": f"批次{bi}概述",
                        "topics": [{"text": f"议题{bi}", "evidence_ids": [eid]}],
                        "decisions": [],
                        "actions": [],
                        "open_questions": [],
                    }
                if before_dispatch:
                    before_dispatch()
                return {
                    "overview": "合并概述，完整覆盖全部合成讨论。",
                    "topics": [n["topics"][0] for n in content["chunk_notes"]][:16],
                    "decisions": [],
                    "actions": [],
                    "open_questions": [],
                }

            runtime = WorkbenchRuntime(wb, model=model)
            resources.callback(runtime.close)
            with patch.object(wb, "check_summary_work", side_effect=spy_check), patch.object(
                model, "call", side_effect=fake_call
            ):
                runtime._summarize(agent, {**work, "max_workers": 4}, model)

            summary = wb.snapshot(owner, mid)["meeting"]["summary"]
            self.assertEqual(summary["state"], "completed")
            # Exactly one correction request (batch 2 retry) must record is_correction=True
            corrections = [row for row in observed if row[2] is True]
            normals = [row for row in observed if row[1] == "extract" and row[2] is False]
            reviews = [row for row in observed if row[1] == "review" and row[2] is False]
            self.assertEqual(len(corrections), 1)
            self.assertEqual(corrections[0][1], "extract")
            self.assertGreaterEqual(len(normals), 4)
            self.assertGreaterEqual(len(reviews), 1)

    def test_in_flight_sibling_response_does_not_clear_unknown_dispatch_on_disconnect(self):
        """If req1 returns HTTP 200 while req2 drops connection, dispatch MUST remain 'unknown'."""
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp)
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True},
                },
            )
            wb = app.extensions["workbench"]
            resources.callback(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]
            both_entered = threading.Barrier(2)
            req1_done = threading.Event()

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length))
                    prompt = json.loads(body["messages"][1]["content"])
                    bi = prompt["batch_index"]
                    try:
                        both_entered.wait(timeout=3)
                    except threading.BrokenBarrierError:
                        pass
                    if bi == 1:
                        eid = prompt["segments"][0]["evidence_id"]
                        payload = {
                            "overview": "批次1概述",
                            "topics": [{"text": "议题1", "evidence_ids": [eid]}],
                            "decisions": [],
                            "actions": [],
                            "open_questions": [],
                        }
                        raw = json.dumps(
                            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}]}
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        self.wfile.flush()
                        req1_done.set()
                    else:
                        # Wait until req1 finishes its HTTP 200 and calls on_response("dispatched"),
                        # THEN drop the socket without replying so req2 raises OutcomeUnknown.
                        req1_done.wait(timeout=3)
                        time.sleep(0.05)
                        self.connection.close()

            server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
            t.start()
            resources.callback(server.server_close)
            resources.callback(server.shutdown)

            cfg = wb.provider_settings.current.model.model_copy(
                update=dict(
                    provider="openai_compatible",
                    base_url=f"http://127.0.0.1:{server.server_port}",
                    name="synthetic",
                    api_key="fixture-only",
                    timeout_seconds=5,
                )
            )
            wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": cfg})
            wb.meeting_ask.sync_recipient()
            mid = wb.create(
                owner,
                NewMeeting(title="并发断连竞态", data_scope="synthetic", permissions=MeetingPermissions(model=True)),
            )["id"]
            for i in range(10):
                wb.utterance(owner, mid, Utterance(text=f"并发片段{i}。" * 650, segment_id=f"s{i}"))
            wb.control(owner, mid, "end")
            work = wb.summary_work(agent)
            model = TextModel(ModelBudget(root / "usage.sqlite3", limit="unlimited"), cfg)
            resources.callback(model.close)
            runtime = WorkbenchRuntime(wb, model=model)
            resources.callback(runtime.close)
            runtime._summarize(agent, {**work, "max_workers": 2}, model)

            summary = wb.snapshot(owner, mid)["meeting"]["summary"]
            self.assertEqual(summary["state"], "outcome_unknown")
            self.assertEqual(summary["attempt"]["dispatch"], "unknown")

    # ------------------------------------------------------------------
    # 4. Harsh Condition 1: Huge account data (4h / 160-call v2 + 40-chunk v1)
    # ------------------------------------------------------------------
    def test_harsh_1_huge_4h_v2_and_40_chunk_v1_speedup_and_parity(self):
        segs, _cat, pgs = _synthetic_v2_segments(target_pages=20)
        work_v2 = {"meeting": {"id": "m-4h-huge", "title": "四小时大样本"}, "segments": segs}

        def fast_rtt(_contract, _data):
            return 0.008

        t0 = time.perf_counter()
        serial_v2 = generate(_make_rich_v2_model(pgs, delay_fn=fast_rtt), {**work_v2, "max_workers": 1})
        t_serial = time.perf_counter() - t0

        track = {"calls": 0, "in_flight": 0, "max_in_flight": 0, "threads": set()}
        t1 = time.perf_counter()
        par_v2 = generate(
            _make_rich_v2_model(pgs, delay_fn=fast_rtt, track=track),
            {**work_v2, "max_workers": 6},
        )
        t_par = time.perf_counter() - t1

        self.assertEqual(par_v2, serial_v2)
        self.assertEqual(track["max_in_flight"], 6)
        self.assertGreaterEqual(t_serial / max(t_par, 1e-6), 3.0)

        # 40-chunk v1 map-reduce (54 calls)
        segs_v1 = _synthetic_v1_segments(target_chunks=40)
        work_v1 = {"meeting": {"id": "m-v1-40", "title": "四十块大样本"}, "segments": segs_v1}

        def v1_mock(system, content, **kwargs):
            time.sleep(0.006)
            if "segments" in content:
                eid = content["segments"][0]["evidence_id"]
                return {
                    "overview": f"批次{content['batch_index']}概述",
                    "topics": [{"text": f"议题{content['batch_index']}", "evidence_ids": [eid]}],
                    "decisions": [],
                    "actions": [],
                    "open_questions": [],
                }
            return {
                "overview": "合并概述",
                "topics": [n["topics"][0] for n in content["chunk_notes"]][:16],
                "decisions": [],
                "actions": [],
                "open_questions": [],
            }

        m = TextModel(None)
        self.addCleanup(m.close)
        with patch.object(m, "call", side_effect=v1_mock):
            t2 = time.perf_counter()
            s_v1 = m.summarize({**work_v1, "max_workers": 1})
            dt_s = time.perf_counter() - t2
            t3 = time.perf_counter()
            p_v1 = m.summarize({**work_v1, "max_workers": 6})
            dt_p = time.perf_counter() - t3
        self.assertEqual(p_v1, s_v1)
        self.assertGreaterEqual(dt_s / max(dt_p, 1e-6), 2.5)

    # ------------------------------------------------------------------
    # 5. Harsh Condition 2: Slow / jittery network + HTTP 429 AIMD backoff
    # ------------------------------------------------------------------
    def test_harsh_2_jittery_network_and_429_aimd_recovery_without_thundering_herd(self):
        segs, _cat, pgs = _synthetic_v2_segments(target_pages=8)
        work = {
            "meeting": {"id": "m-429", "title": "限流弹性验证"},
            "segments": segs,
            "max_workers": 6,
            "rate_limit_base_delay": 0.01,
            "rate_limit_max_retries": 2,
        }
        serial = generate(_make_rich_v2_model(pgs), {**work, "max_workers": 1})

        # Inject transient 429 on first attempt of spans in pages 1, 3, 5 + jittery latency
        injected = set()
        inj_lock = threading.Lock()
        rng = random.Random(7)

        def fail_once_429(contract, data):
            if contract is ScanPage and data["pass"] == "extract":
                first_span = data["segments"][0]["span"]
                with inj_lock:
                    if first_span in (pgs[1][0], pgs[3][0], pgs[5][0]) and first_span not in injected:
                        injected.add(first_span)
                        err = ModelRequestError(429, code="rate_limit_exceeded")
                        err.diagnostic = {"http_status": 429, "retry_after_seconds": 0.015}
                        raise err

        def jitter_delay(_contract, _data):
            with inj_lock:
                return rng.uniform(0.002, 0.025)

        recovered = generate(
            _make_rich_v2_model(pgs, delay_fn=jitter_delay, fail_hook=fail_once_429),
            work,
        )
        # Same facts & coverage (requests count includes the 3 retried 429 attempts)
        self.assertEqual(recovered["facts"], serial["facts"])
        self.assertEqual(recovered["coverage"]["extract"], serial["coverage"]["extract"])
        self.assertEqual(recovered["coverage"]["review"], serial["coverage"]["review"])
        self.assertEqual(recovered["coverage"]["requests"], serial["coverage"]["requests"] + 3)

        # Direct AIMD unit verification on _RateLimitGate: 429 halves limit & does not retry permanent quota error
        gate = _RateLimitGate(6, base_delay=0.005, max_retries=2)
        gate.record_rate_limit(0, retry_after=0.01)
        self.assertEqual(gate.current_limit, 3)
        self.assertEqual(gate.rate_limit_hits, 1)
        gate.record_rate_limit(1, retry_after=0.01)
        self.assertEqual(gate.current_limit, 1)

        # Permanent insufficient_quota 429 must NEVER retry
        perm_attempts = {"n": 0}
        def permanent_429(_contract, _data):
            with inj_lock:
                perm_attempts["n"] += 1
            raise ModelRequestError(429, code="insufficient_quota")

        with self.assertRaises(ModelRequestError) as ctx:
            generate(_make_rich_v2_model(pgs, fail_hook=permanent_429), work)
        self.assertEqual(ctx.exception.code, "insufficient_quota")
        self.assertLessEqual(perm_attempts["n"], 6)

    # ------------------------------------------------------------------
    # 6. Harsh Condition 3: Constrained device (env clamp, serial fast-path, zero thread leaks,
    #    real HTTP concurrency via SUMMARY_MODEL_SLOTS without touching MODEL_SLOTS)
    # ------------------------------------------------------------------
    def test_harsh_3_bounded_workers_env_clamp_serial_no_spawn_and_zero_thread_leaks(self):
        # Env clamping & invalid values
        for raw, expected in (
            ("1", 1),
            ("4", 4),
            ("6", 6),
            ("999", MAX_MINUTES_WORKERS),
            ("0", 1),
            ("-5", 1),
            ("not-an-int", DEFAULT_MINUTES_MAX_WORKERS),
            ("", DEFAULT_MINUTES_MAX_WORKERS),
        ):
            with self.subTest(env=raw), patch.dict(os.environ, {MINUTES_MAX_WORKERS_ENV: raw}):
                self.assertEqual(resolve_max_workers(), expected)
        self.assertEqual(resolve_max_workers(True), DEFAULT_MINUTES_MAX_WORKERS)

        # Serial fast-path (max_workers=1 or len(items)==1) must execute strictly on caller thread
        caller_tid = threading.get_ident()
        tids_serial = parallel_map_ordered(range(5), lambda _: threading.get_ident(), max_workers=1)
        self.assertEqual(set(tids_serial), {caller_tid})
        tids_single = parallel_map_ordered([1], lambda _: threading.get_ident(), max_workers=6)
        self.assertEqual(tids_single, [caller_tid])

        # Thread leak check across repeated success & error runs
        before_threads = threading.active_count()
        segs, _cat, pgs = _synthetic_v2_segments(target_pages=6)
        for _ in range(3):
            generate(
                _make_rich_v2_model(pgs),
                {"meeting": {"id": "m-leak", "title": "线程检查"}, "segments": segs, "max_workers": 6},
            )
            with self.assertRaises(RuntimeError):
                parallel_map_ordered(
                    range(12),
                    lambda i: (_ for _ in ()).throw(RuntimeError("boom")) if i == 2 else time.sleep(0.005),
                    max_workers=6,
                )
        self.assertLessEqual(threading.active_count(), before_threads)

        # Real loopback HTTP concurrency: summary uses SUMMARY_MODEL_SLOTS (reaches 4+)
        # while MODEL_SLOTS(3) and BACKGROUND_MODEL_SLOTS(2) stay untouched for realtime!
        entered = threading.Barrier(4)
        active = {"cur": 0, "max": 0}
        a_lock = threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                prompt = json.loads(body["messages"][1]["content"])
                with a_lock:
                    active["cur"] += 1
                    active["max"] = max(active["max"], active["cur"])
                try:
                    if "segments" in prompt:
                        try:
                            entered.wait(timeout=3)
                        except threading.BrokenBarrierError:
                            pass
                        eid = prompt["segments"][0]["evidence_id"]
                        out = {
                            "overview": "合成概述",
                            "topics": [{"text": f"批次{prompt['batch_index']}", "evidence_ids": [eid]}],
                            "decisions": [],
                            "actions": [],
                            "open_questions": [],
                        }
                    else:
                        out = {
                            "overview": "合并合成概述",
                            "topics": [n["topics"][0] for n in prompt["chunk_notes"]][:16],
                            "decisions": [],
                            "actions": [],
                            "open_questions": [],
                        }
                    raw = json.dumps(
                        {"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}, "finish_reason": "stop"}]}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                finally:
                    with a_lock:
                        active["cur"] -= 1

        server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
        srv_thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            budget = ModelBudget(Path(tmp) / "usage.sqlite3", limit="unlimited")
            resources.callback(budget.close)
            cfg = ModelService(
                provider="openai_compatible",
                base_url=f"http://127.0.0.1:{server.server_port}",
                name="synthetic",
                api_key="fixture-only",
            )
            model = TextModel(budget, cfg)
            resources.callback(model.close)
            # Hold all 2 BACKGROUND_MODEL_SLOTS to prove summary does not deadlock or contend on them!
            with BACKGROUND_MODEL_SLOTS, BACKGROUND_MODEL_SLOTS:
                # Realtime slot (1 remaining in MODEL_SLOTS) must still be acquirable
                self.assertTrue(MODEL_SLOTS.acquire(blocking=False))
                MODEL_SLOTS.release()
                model.summarize(
                    {
                        "meeting": {"id": "m-http-slots", "title": "并发槽位"},
                        "segments": _synthetic_v1_segments(target_chunks=4),
                        "max_workers": 4,
                    }
                )
        self.assertEqual(active["max"], 4)

    # ------------------------------------------------------------------
    # 7. Harsh Condition 4: Mid-flight disconnect / cancellation / budget pause /
    #    partial exception / deterministic lowest-index error propagation
    # ------------------------------------------------------------------
    def test_harsh_4_cancellation_budget_pause_and_partial_failures_matrix(self):
        segs, _cat, pgs = _synthetic_v2_segments(target_pages=16)

        failure_cases = (
            ("budget_pause", fee.BudgetPause("额度暂停")),
            ("outcome_unknown", OutcomeUnknown(diagnostic={"code": "connection_error"})),
            ("permission_revoked", LiveError("本场模型授权已关闭", 409, code="summary_permission_revoked")),
            ("server_500", ModelRequestError(500)),
        )

        for label, exc_to_raise in failure_cases:
            with self.subTest(pipeline="v2", failure=label):
                calls = {"n": 0}
                c_lock = threading.Lock()
                tripped = threading.Event()
                before_threads = threading.active_count()

                def fail_on_second(contract, data):
                    with c_lock:
                        calls["n"] += 1
                        cur = calls["n"]
                    if cur == 2 and not tripped.is_set():
                        tripped.set()
                        raise exc_to_raise
                    time.sleep(0.015)

                with self.assertRaises(type(exc_to_raise)):
                    generate(
                        _make_rich_v2_model(pgs, fail_hook=fail_on_second),
                        {
                            "meeting": {"id": f"m-fail-{label}", "title": "异常中止"},
                            "segments": segs,
                            "max_workers": 4,
                        },
                    )
                # Pending pages beyond the first wave must cancel without dispatching
                self.assertLessEqual(calls["n"], 5)
                self.assertLessEqual(threading.active_count(), before_threads)

        # External cancel_event stops both v2 and v1 immediately mid-flight
        for pipeline in ("v2", "v1"):
            with self.subTest(pipeline=pipeline, failure="external_cancel"):
                ext_cancel = threading.Event()
                calls = {"n": 0}
                c_lock = threading.Lock()
                before_threads = threading.active_count()

                if pipeline == "v2":
                    def trip_cancel(contract, data):
                        with c_lock:
                            calls["n"] += 1
                            if calls["n"] >= 2:
                                ext_cancel.set()
                        time.sleep(0.015)

                    with self.assertRaises(LiveError):
                        generate(
                            _make_rich_v2_model(pgs, fail_hook=trip_cancel),
                            {
                                "meeting": {"id": "m-ext-cancel-v2", "title": "外部取消"},
                                "segments": segs,
                                "max_workers": 4,
                                "cancel_event": ext_cancel,
                            },
                        )
                    self.assertLessEqual(calls["n"], 5)
                else:
                    segs_v1 = _synthetic_v1_segments(target_chunks=16)

                    def v1_cancel_call(system, content, **kwargs):
                        with c_lock:
                            calls["n"] += 1
                            if calls["n"] >= 2:
                                ext_cancel.set()
                        time.sleep(0.015)
                        eid = content["segments"][0]["evidence_id"]
                        return {
                            "overview": "合成概述",
                            "topics": [{"text": "议题", "evidence_ids": [eid]}],
                            "decisions": [],
                            "actions": [],
                            "open_questions": [],
                        }

                    model = TextModel(None)
                    try:
                        with patch.object(model, "call", side_effect=v1_cancel_call), self.assertRaises(LiveError):
                            model.summarize(
                                {
                                    "meeting": {"id": "m-ext-cancel-v1", "title": "外部取消V1"},
                                    "segments": segs_v1,
                                    "max_workers": 4,
                                    "cancel_event": ext_cancel,
                                }
                            )
                    finally:
                        model.close()
                    self.assertLessEqual(calls["n"], 5)
                self.assertLessEqual(threading.active_count(), before_threads)

        # Deterministic lowest-index exception propagation when two workers fail concurrently
        gate_b = threading.Barrier(2)

        def dual_fail(idx):
            if idx in (1, 3):
                gate_b.wait(timeout=3)
                if idx == 1:
                    time.sleep(0.015)  # Fails slightly LATER than idx=3, but has lower index
                    raise ValueError("error-at-index-1")
                raise RuntimeError("error-at-index-3")
            time.sleep(0.03)
            return idx

        with self.assertRaisesRegex(ValueError, "error-at-index-1"):
            parallel_map_ordered(range(6), dual_fail, max_workers=4)

    def test_v2_threads_stage_parallel_parity_and_chained_supersession(self):
        """Verify parallel threads() produces exact same mutations on chained links & multi-group earlier scans."""
        segs = [
            {
                "id": f"ts-{i}",
                "revision": 1,
                "text": f"讨论事项{i}，范围区甲。",
                "source": "microphone",
                "capture_epoch": "e1",
                "audio_start_ms": i * 1000,
                "audio_end_ms": i * 1000 + 800,
            }
            for i in range(26)
        ]
        cat = catalog(segs)

        def make_facts_list():
            fs = []
            for i in range(1, 27):
                fs.append(
                    {
                        "id": f"f-{i}",
                        "kind": "action",
                        "topic": f"t-{i}",
                        "text": cat[i]["text"],
                        "source_refs": [
                            {
                                "segment_id": f"ts-{i - 1}",
                                "revision": 1,
                                "start": 0,
                                "end": len(cat[i]["text"]),
                                "quote": cat[i]["text"],
                                "source": "microphone",
                                "start_ms": (i - 1) * 1000,
                                "end_ms": (i - 1) * 1000 + 800,
                                "relation": "direct",
                                "epoch": "e1",
                                "disputed": False,
                            }
                        ],
                        "fields": {"scope": "区甲"},
                        "roles": {},
                        "linkage": "independent",
                        "status": "assigned",
                        "mentions": 1,
                    }
                )
            # Chain: f-1 <- f-20 (correction) <- f-25 (cancellation); f-26 restates f-2
            fs[19]["linkage"] = "correction"
            fs[24]["linkage"] = "cancellation"
            fs[25]["linkage"] = "restatement"
            return fs

        def make_thread_call(*, delay=False, track=None):
            lock = threading.Lock()

            def call(label, instr, d, contract, validate):
                if track is not None:
                    with lock:
                        track["in_flight"] += 1
                        track["max_in_flight"] = max(track["max_in_flight"], track["in_flight"])
                try:
                    if delay:
                        time.sleep(0.01)
                    edges = []
                    new_span = d["new"]["raw_ids"][0]
                    target_map = {20: (1, "correction"), 25: (20, "cancellation"), 26: (2, "restatement")}
                    want = target_map.get(new_span)
                    if want is not None:
                        for item in d["earlier"]:
                            if item["raw_ids"][0] == want[0]:
                                edges.append(
                                    {
                                        "item": item["item"],
                                        "relation": want[1],
                                        "proof": [
                                            {"span": want[0], "quote": cat[want[0]]["text"]},
                                            {"span": new_span, "quote": cat[new_span]["text"]},
                                        ],
                                    }
                                )
                    return validate(contract.model_validate({"edges": edges}))
                finally:
                    if track is not None:
                        with lock:
                            track["in_flight"] -= 1

            return call

        serial_facts = threads(make_facts_list(), cat, make_thread_call(), max_workers=1)
        track = {"in_flight": 0, "max_in_flight": 0}
        parallel_facts = threads(make_facts_list(), cat, make_thread_call(delay=True, track=track), max_workers=6)

        self.assertEqual(parallel_facts, serial_facts)
        self.assertGreater(track["max_in_flight"], 1)
        self.assertEqual(parallel_facts[0]["status"], "superseded")
        self.assertEqual(parallel_facts[19]["status"], "superseded")
        self.assertEqual(parallel_facts[19]["replaces"], "f-1")
        self.assertEqual(parallel_facts[24]["status"], "cancelled")
        self.assertEqual(parallel_facts[24]["replaces"], "f-20")
        self.assertEqual(parallel_facts[25]["related"], "f-2")

    def test_v2_loopback_http_meter_budget_pause_cancels_pending_and_preserves_checkpoints(self):
        """End-to-end v2 TextModel + Meter + MinutesFence + loopback HTTP:
        verifies ContextVar ACTIVE propagation into worker threads, strict cap
        enforcement without overspending, immediate cancellation of pending pages,
        and preservation of already-completed page checkpoints.
        """
        for dispatched in (True, False):
            with self.subTest(dispatched=dispatched):
                self._check_parallel_budget_pause(dispatched)

    def _check_parallel_budget_pause(self, dispatched):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp)
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {
                        "minutes_v2": True,
                        "model_enabled": True,
                        "model_request_limit": None,
                    },
                },
            )
            wb = app.extensions["workbench"]
            resources.callback(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]

            http_received = {"count": 0}
            h_lock = threading.Lock()
            received = threading.Event()
            cancelled = threading.Event()
            reserved = threading.Event()
            timed_out = threading.Event()
            original_reserve = fee.Meter.reserve
            original_wake = _RateLimitGate.wake_all

            def wait_for(event):
                if not event.wait(timeout=5):
                    timed_out.set()

            def reserve(meter, config, payload):
                # Synchronize only after the real budget transaction releases its
                # lock. A hold is not proof that HTTP handoff has occurred.
                try:
                    ticket = original_reserve(meter, config, payload)
                except fee.BudgetPause:
                    if dispatched:
                        wait_for(received)
                    raise
                reserved.set()
                if not dispatched:
                    wait_for(cancelled)
                return ticket

            def wake(gate):
                # The pipeline sets its actual cancellation flag before waking waiters.
                original_wake(gate)
                cancelled.set()

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length))
                    prompt = json.loads(body["messages"][1]["content"])
                    with h_lock:
                        http_received["count"] += 1
                    received.set()
                    wait_for(cancelled)
                    spans = [s["span"] for s in prompt["segments"]]
                    payload = {"coverage": spans, "claims": []}
                    raw = json.dumps(
                        {
                            "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            srv = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
            srv.start()
            resources.callback(server.server_close)
            resources.callback(server.shutdown)

            cfg = wb.provider_settings.current.model.model_copy(
                update=dict(
                    provider="openai_compatible",
                    base_url=f"http://127.0.0.1:{server.server_port}",
                    name="synthetic",
                    api_key="fixture-only",
                    max_tokens=256,
                    timeout_seconds=10,
                )
            )
            wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": cfg})
            wb.meeting_ask.sync_recipient()

            mid = wb.create(
                owner,
                NewMeeting(title="端到端并发额度门禁", data_scope="synthetic"),
            )["id"]
            segs, _cat, _pgs = _synthetic_v2_segments(target_pages=8)
            for seg in segs:
                wb.utterance(owner, mid, Utterance(text=seg["text"], segment_id=seg["id"]))
            wb.control(owner, mid, "end")

            # Start lease with generous cap, then tighten cap so only ~2 concurrent reserves can fit
            client = app.test_client()
            h = {"Authorization": "Bearer fixture-owner-0"}
            base = f"/live/v2/meetings/{mid}"
            cur = client.get(base + "/minutes/budget", headers=h).json
            self.assertEqual(
                client.put(
                    base + "/minutes/budget",
                    headers=h,
                    json=dict(
                        expected_revision=cur["revision"],
                        currency="CNY",
                        limit="100",
                        input_per_million="10",
                        output_per_million="10",
                    ),
                ).status_code,
                200,
            )
            work = self._claim_review(wb, owner, agent, mid)

            # Tighten cap so at most 2 concurrent page holds (~0.18 CNY each) fit before BudgetPause
            cur2 = client.get(base + "/minutes/budget", headers=h).json
            self.assertEqual(
                client.put(
                    base + "/minutes/budget",
                    headers=h,
                    json=dict(
                        expected_revision=cur2["revision"],
                        currency="CNY",
                        limit="0.40",
                        input_per_million="10",
                        output_per_million="10",
                    ),
                ).status_code,
                200,
            )

            model = TextModel(ModelBudget(root / "usage.sqlite3", limit="unlimited"), cfg)
            resources.callback(model.close)
            runtime = WorkbenchRuntime(wb, model=model)
            resources.callback(runtime.close)
            with patch.object(fee.Meter, "reserve", reserve), patch.object(_RateLimitGate, "wake_all", wake):
                runtime._summarize(agent, {**work, "max_workers": 4}, model)

            self.assertFalse(timed_out.is_set(), "Did not reach the expected budget pause interleaving")
            self.assertTrue(reserved.is_set() and cancelled.is_set())
            self.assertEqual(received.is_set(), dispatched)

            summary = wb.snapshot(owner, mid)["meeting"]["summary"]
            self.assertEqual(summary["state"], "failed")
            self.assertEqual(summary["error"], "budget_exhausted")
            self.assertEqual(summary["error_details"]["code"], "minutes_cost_paused")
            # Must NEVER overspend across all 8 extract + 8 review = 16 pages
            sent = http_received["count"]
            if dispatched:
                self.assertGreaterEqual(sent, 1)
                self.assertLessEqual(sent, 3)
            else:
                self.assertEqual(sent, 0)
            # Completed pages before BudgetPause remain checkpointed in wb_minutes_page
            with wb.store.read_transaction(fenced=True) as db:
                saved_pages = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_page WHERE mid=?", (mid,)
                ).fetchone()[0]
                charges = fee.totals(db, work["meeting"]["project_id"], mid)
            self.assertEqual(saved_pages, sent)
            # 500 input + 100 output tokens at 10 CNY per million. All unsent
            # holds must be released and every received page billed exactly once.
            self.assertEqual(charges, (sent * fee.money("0.006"), 0, 0, sent))

    def test_v2_loopback_http_transient_429_releases_meter_hold_and_permanent_429_does_not_retry(self):
        """Regression test for P1 #1:
        - Transient HTTP 429 retries via _RateLimitGate must release held Meter tickets
          via meter.unused(cost_ticket): 0 leaked state='held' rows, uncertain_hold=='0',
          unpriced_calls==0, no false BudgetPause under limit='2.00' CNY, and accurate
          final settlement on HTTP 200.
        - Permanent HTTP 429 (insufficient_quota) must NOT retry and must preserve
          existing budget/error semantics.
        """
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp)
            app = create_app(
                root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {
                        "minutes_v2": True,
                        "model_enabled": True,
                        "model_request_limit": None,
                    },
                },
            )
            wb = app.extensions["workbench"]
            resources.callback(wb.store.close)
            seed = wb.store.seed(fixture=True)
            owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]

            mode = {"kind": "transient_429"}
            attempts_by_key = {}
            status_counts = {429: 0, 200: 0}
            h_lock = threading.Lock()

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length))
                    prompt = json.loads(body["messages"][1]["content"])
                    pass_name = prompt["pass"]
                    spans = [s["span"] for s in prompt["segments"]]
                    req_key = (mode["kind"], pass_name, spans[0])
                    with h_lock:
                        attempt = attempts_by_key.get(req_key, 0) + 1
                        attempts_by_key[req_key] = attempt

                    if mode["kind"] == "permanent_429":
                        with h_lock:
                            status_counts[429] += 1
                        raw = json.dumps(
                            {"error": {"code": "insufficient_quota", "message": "fixture quota exhausted"}}
                        ).encode("utf-8")
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Retry-After", "0")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    # Inject 2 transient 429s before returning 200 on every extract page.
                    # With 2 extract pages and ~0.51+ CNY per hold, 4 leaked holds would
                    # exceed limit='2.00' CNY and trigger a false BudgetPause without the fix.
                    if pass_name == "extract" and attempt <= 2:
                        with h_lock:
                            status_counts[429] += 1
                        raw = json.dumps(
                            {"error": {"code": "rate_limit_exceeded", "message": "fixture rate limit"}}
                        ).encode("utf-8")
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Retry-After", "0")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    with h_lock:
                        status_counts[200] += 1
                    payload = {"coverage": spans, "claims": []}
                    raw = json.dumps(
                        {
                            "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            srv = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
            srv.start()
            resources.callback(server.server_close)
            resources.callback(server.shutdown)

            cfg = wb.provider_settings.current.model.model_copy(
                update=dict(
                    provider="openai_compatible",
                    base_url=f"http://127.0.0.1:{server.server_port}",
                    name="synthetic",
                    api_key="fixture-only",
                    max_tokens=256,
                    timeout_seconds=10,
                )
            )
            wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": cfg})
            wb.meeting_ask.sync_recipient()

            client = app.test_client()
            h = {"Authorization": "Bearer fixture-owner-0"}
            segs, _cat, pgs = _synthetic_v2_segments(target_pages=2)
            self.assertEqual(len(pgs), 2)

            model = TextModel(ModelBudget(root / "usage.sqlite3", limit="unlimited"), cfg)
            resources.callback(model.close)
            runtime = WorkbenchRuntime(wb, model=model)
            resources.callback(runtime.close)

            # Case 1: Priced meeting with limit='2.00' CNY and 2 transient 429s before 200 per extract page
            mid = wb.create(
                owner,
                NewMeeting(title="429临时限流释放预留验证", data_scope="synthetic"),
            )["id"]
            for seg in segs:
                wb.utterance(owner, mid, Utterance(text=seg["text"], segment_id=seg["id"]))
            wb.control(owner, mid, "end")

            base = f"/live/v2/meetings/{mid}"
            cur = client.get(base + "/minutes/budget", headers=h).json
            self.assertEqual(
                client.put(
                    base + "/minutes/budget",
                    headers=h,
                    json=dict(
                        expected_revision=cur["revision"],
                        currency="CNY",
                        limit="2.00",
                        input_per_million="25",
                        output_per_million="25",
                    ),
                ).status_code,
                200,
            )
            work = self._claim_review(wb, owner, agent, mid)

            runtime._summarize(
                agent,
                {**work, "max_workers": 2, "rate_limit_base_delay": 0.01},
                model,
            )

            summary = wb.snapshot(owner, mid)["meeting"]["summary"]
            self.assertEqual(summary["state"], "completed")
            self.assertIsNone(summary.get("error"))
            self.assertEqual(status_counts[429], 4)
            self.assertEqual(status_counts[200], 4)

            with wb.store.read_transaction(fenced=True) as db:
                held_rows = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_charge WHERE mid=? AND state='held'",
                    (mid,),
                ).fetchone()[0]
                metered_rows = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_charge WHERE mid=? AND state='metered'",
                    (mid,),
                ).fetchone()[0]
            self.assertEqual(held_rows, 0)
            self.assertEqual(metered_rows, 4)

            budget = client.get(base + "/minutes/budget", headers=h).json
            self.assertEqual(budget["uncertain_hold"], "0")
            self.assertEqual(budget["unpriced_calls"], 0)
            self.assertEqual(budget["attempts"], 4)
            self.assertEqual(budget["usage_cost"], "0.06")
            self.assertIsNone(budget["paused_reason"])

            # Case 2: Unpriced meeting hitting transient 429s must not leak phantom held/unpriced rows
            mode["kind"] = "transient_429_unpriced"
            mid_unpriced = wb.create(
                owner,
                NewMeeting(title="429未定价不漏行验证", data_scope="synthetic"),
            )["id"]
            for seg in segs:
                wb.utterance(owner, mid_unpriced, Utterance(text=seg["text"], segment_id=seg["id"]))
            wb.control(owner, mid_unpriced, "end")
            work_unpriced = self._claim_review(wb, owner, agent, mid_unpriced)
            self.assertIsNotNone(work_unpriced)

            runtime._summarize(
                agent,
                {**work_unpriced, "max_workers": 2, "rate_limit_base_delay": 0.01},
                model,
            )
            self.assertEqual(wb.snapshot(owner, mid_unpriced)["meeting"]["summary"]["state"], "completed")
            with wb.store.read_transaction(fenced=True) as db:
                unpriced_held = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_charge WHERE mid=? AND state='held'",
                    (mid_unpriced,),
                ).fetchone()[0]
                unpriced_total = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_charge WHERE mid=?",
                    (mid_unpriced,),
                ).fetchone()[0]
            self.assertEqual(unpriced_held, 0)
            self.assertEqual(unpriced_total, 4)

            # Case 3: Permanent 429 (insufficient_quota) must NOT retry and keeps existing budget/error semantics
            mode["kind"] = "permanent_429"
            status_counts[429] = 0
            mid_perm = wb.create(
                owner,
                NewMeeting(title="429永久配额不足不重试验证", data_scope="synthetic"),
            )["id"]
            for seg in segs:
                wb.utterance(owner, mid_perm, Utterance(text=seg["text"], segment_id=seg["id"]))
            wb.control(owner, mid_perm, "end")

            base_perm = f"/live/v2/meetings/{mid_perm}"
            cur_perm = client.get(base_perm + "/minutes/budget", headers=h).json
            self.assertEqual(
                client.put(
                    base_perm + "/minutes/budget",
                    headers=h,
                    json=dict(
                        expected_revision=cur_perm["revision"],
                        currency="CNY",
                        limit="2.00",
                        input_per_million="25",
                        output_per_million="25",
                    ),
                ).status_code,
                200,
            )
            work_perm = self._claim_review(wb, owner, agent, mid_perm)
            self.assertIsNotNone(work_perm)

            runtime._summarize(
                agent,
                {**work_perm, "max_workers": 2, "rate_limit_base_delay": 0.01},
                model,
            )

            perm_summary = wb.snapshot(owner, mid_perm)["meeting"]["summary"]
            self.assertEqual(perm_summary["state"], "failed")
            self.assertEqual(perm_summary["error"], "request_failed")
            self.assertEqual(perm_summary["error_details"]["http_status"], 429)
            self.assertEqual(perm_summary["error_details"]["provider_code"], "insufficient_quota")
            perm_page_attempts = {
                k: v for k, v in attempts_by_key.items() if k[0] == "permanent_429"
            }
            self.assertGreaterEqual(len(perm_page_attempts), 1)
            self.assertLessEqual(status_counts[429], 2)
            self.assertTrue(all(v == 1 for v in perm_page_attempts.values()))
            with wb.store.read_transaction(fenced=True) as db:
                perm_held = db.execute(
                    "SELECT COUNT(*) FROM wb_minutes_charge WHERE mid=? AND state='held'",
                    (mid_perm,),
                ).fetchone()[0]
            self.assertEqual(perm_held, status_counts[429])
            perm_budget = client.get(base_perm + "/minutes/budget", headers=h).json
            self.assertGreater(float(perm_budget["uncertain_hold"]), 0)

    def test_outcome_unknown_prioritized_over_lower_index_errors_unit_and_e2e(self):
        """Regression test for P1 #2:
        - parallel_map_ordered must prioritize RequestOutcomeUnknown / OutcomeUnknown
          over any lower-index non-unknown exception (e.g. ValueError, ModelRequestError(500)).
        - End-to-end WorkbenchRuntime._summarize must land in summary.state == 'outcome_unknown'
          when Page 0 fails with HTTP 500 or ValueError while already-dispatched Page 2
          raises RequestOutcomeUnknown / OutcomeUnknown.
        """
        # 1. Unit tests on parallel_map_ordered
        with self.subTest(scope="unit", lower="ValueError", higher="RequestOutcomeUnknown"):
            barrier = threading.Barrier(2)

            def worker(idx):
                if idx in (0, 2):
                    barrier.wait(timeout=3)
                    if idx == 0:
                        raise ValueError("page-0-contract-error")
                    time.sleep(0.025)
                    raise RequestOutcomeUnknown(diagnostic={"code": "read_timeout", "page": 2})
                time.sleep(0.04)
                return idx

            with self.assertRaises(RequestOutcomeUnknown) as ctx:
                parallel_map_ordered(range(4), worker, max_workers=4)
            self.assertEqual(ctx.exception.diagnostic["code"], "read_timeout")

        with self.subTest(scope="unit", lower="ModelRequestError(500)", higher="two_OutcomeUnknown"):
            barrier = threading.Barrier(3)

            def worker_multi(idx):
                if idx in (0, 2, 3):
                    barrier.wait(timeout=3)
                    if idx == 0:
                        raise ModelRequestError(500)
                    if idx == 2:
                        time.sleep(0.03)
                        raise OutcomeUnknown(diagnostic={"code": "connection_interrupted", "page": 2})
                    time.sleep(0.015)
                    raise OutcomeUnknown(diagnostic={"code": "read_timeout", "page": 3})
                time.sleep(0.05)
                return idx

            with self.assertRaises(OutcomeUnknown) as ctx:
                parallel_map_ordered(range(4), worker_multi, max_workers=4)
            # Lowest-index RequestOutcomeUnknown (index 2) wins deterministically
            self.assertEqual(ctx.exception.diagnostic["page"], 2)

        # 2. End-to-end WorkbenchRuntime._summarize (v2 loopback HTTP: Page 0 HTTP 500 + Page 2 socket drop)
        with self.subTest(scope="e2e", pipeline="v2_http_500_vs_socket_drop"):
            with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
                root = Path(tmp)
                app = create_app(
                    root / "state.sqlite3",
                    {
                        "TESTING": True,
                        "WORKBENCH_ROOT": root / "meetings",
                        "WORKBENCH_CAPABILITIES": {
                            "minutes_v2": True,
                            "model_enabled": True,
                            "model_request_limit": None,
                        },
                    },
                )
                wb = app.extensions["workbench"]
                resources.callback(wb.store.close)
                seed = wb.store.seed(fixture=True)
                owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]

                segs, _cat, pgs = _synthetic_v2_segments(target_pages=4)
                self.assertEqual(len(pgs), 4)
                page0_span = pgs[0][0]
                page2_span = pgs[2][0]
                both_dispatched = threading.Barrier(2)
                page0_replied = threading.Event()

                class Handler(http.server.BaseHTTPRequestHandler):
                    def log_message(self, *_):
                        pass

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length", "0"))
                        body = json.loads(self.rfile.read(length))
                        prompt = json.loads(body["messages"][1]["content"])
                        spans = [s["span"] for s in prompt["segments"]]
                        first_span = spans[0]
                        if first_span in (page0_span, page2_span):
                            try:
                                both_dispatched.wait(timeout=3)
                            except threading.BrokenBarrierError:
                                pass
                            if first_span == page0_span:
                                raw = json.dumps(
                                    {"error": {"code": "server_error", "message": "fixture 500"}}
                                ).encode("utf-8")
                                self.send_response(500)
                                self.send_header("Content-Type", "application/json")
                                self.send_header("Content-Length", str(len(raw)))
                                self.end_headers()
                                self.wfile.write(raw)
                                self.wfile.flush()
                                page0_replied.set()
                                return
                            # Ensure Page 0's 500 is received and recorded first, then drop Page 2's socket
                            page0_replied.wait(timeout=3)
                            time.sleep(0.05)
                            self.connection.close()
                            return

                        time.sleep(0.03)
                        payload = {"coverage": spans, "claims": []}
                        raw = json.dumps(
                            {
                                "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)

                server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
                server.daemon_threads = True
                srv = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
                srv.start()
                resources.callback(server.server_close)
                resources.callback(server.shutdown)

                cfg = wb.provider_settings.current.model.model_copy(
                    update=dict(
                        provider="openai_compatible",
                        base_url=f"http://127.0.0.1:{server.server_port}",
                        name="synthetic",
                        api_key="fixture-only",
                        max_tokens=256,
                        timeout_seconds=10,
                    )
                )
                wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": cfg})
                wb.meeting_ask.sync_recipient()

                mid = wb.create(
                    owner,
                    NewMeeting(title="端到端OutcomeUnknown优先级验证V2", data_scope="synthetic"),
                )["id"]
                for seg in segs:
                    wb.utterance(owner, mid, Utterance(text=seg["text"], segment_id=seg["id"]))
                wb.control(owner, mid, "end")
                work = self._claim_review(wb, owner, agent, mid)

                model = TextModel(ModelBudget(root / "usage.sqlite3", limit="unlimited"), cfg)
                resources.callback(model.close)
                runtime = WorkbenchRuntime(wb, model=model)
                resources.callback(runtime.close)
                runtime._summarize(agent, {**work, "max_workers": 4}, model)

                summary = wb.snapshot(owner, mid)["meeting"]["summary"]
                self.assertEqual(summary["state"], "outcome_unknown")
                self.assertEqual(summary["error"], "outcome_unknown")
                self.assertEqual(summary["attempt"]["dispatch"], "unknown")

        # 3. End-to-end WorkbenchRuntime._summarize (v1: Page 0 ValueError + Page 2 RequestOutcomeUnknown)
        with self.subTest(scope="e2e", pipeline="v1_value_error_vs_request_outcome_unknown"):
            with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
                root = Path(tmp)
                app = create_app(
                    root / "state.sqlite3",
                    {
                        "TESTING": True,
                        "WORKBENCH_ROOT": root / "meetings",
                        "WORKBENCH_CAPABILITIES": {"model_enabled": True},
                    },
                )
                wb = app.extensions["workbench"]
                resources.callback(wb.store.close)
                seed = wb.store.seed(fixture=True)
                owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]

                mid = wb.create(
                    owner,
                    NewMeeting(
                        title="端到端OutcomeUnknown优先级验证V1",
                        data_scope="synthetic",
                        permissions=MeetingPermissions(model=True),
                    ),
                )["id"]
                for i in range(20):
                    wb.utterance(
                        owner,
                        mid,
                        Utterance(text=f"并发片段{i:02d}。" * 500, segment_id=f"syn-v1-ou-{i:02d}"),
                    )
                wb.control(owner, mid, "end")
                work = wb.summary_work(agent)
                self.assertIsNotNone(work)

                both_started = threading.Barrier(2)

                def fake_structured(system, content, contract, validate=None, **kwargs):
                    bi = content["batch_index"]
                    if bi in (1, 3):
                        both_started.wait(timeout=3)
                        if bi == 1:
                            raise ValueError("batch-1-contract-invalid")
                        time.sleep(0.03)
                        raise RequestOutcomeUnknown(diagnostic={"code": "connection_interrupted"})
                    time.sleep(0.04)
                    eid = content["segments"][0]["evidence_id"]
                    return {
                        "overview": f"批次{bi}概述",
                        "topics": [{"text": f"议题{bi}", "evidence_ids": [eid]}],
                        "decisions": [],
                        "actions": [],
                        "open_questions": [],
                    }

                model = TextModel(ModelBudget(root / "usage.sqlite3", limit="unlimited"), wb.provider_settings.current.model)
                resources.callback(model.close)
                runtime = WorkbenchRuntime(wb, model=model)
                resources.callback(runtime.close)
                with patch.object(model, "_structured", side_effect=fake_structured):
                    runtime._summarize(agent, {**work, "max_workers": 4}, model)

                summary = wb.snapshot(owner, mid)["meeting"]["summary"]
                self.assertEqual(summary["state"], "outcome_unknown")
                self.assertEqual(summary["error"], "outcome_unknown")


if __name__ == "__main__":
    unittest.main()
