"""50WH Round-5 regression, bit-exact parity, and 4-harsh-condition tests for:
1. WorkbenchRuntime.notify() scoped throttle reset, no live-meeting throttle collapse, no failing-worker busy-spin,
   _tick_learning() success-only reset, install_configuration() & wb.permissions() wakeups
2. Bounded catch-up queues: Workbench.refiner_work() (including >32-segment 15s burst pending_refinement hold)
   & Workbench.coordinator_work() (with upper time bound on distinct_utterances)
3. BusinessMemory hotpaths: _review_segments() filter order & pre-indexed cues, wb_bm_seg_epoch O(1) view/stats cache,
   pre-serialized UTF-8 JSON bytes on GET /live/v2/settings/business-memory, single-_view() mutation routes, and backfill IN prefetch
4. minutes_service.verified_cards() shallow/direct local-material check with exact fallback parity (including history meeting_evidence)

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from live.business_memory import (
    BusinessMemory,
    _FINAL_DECISION_CUE,
    _has,
)
from live.meeting_archive import distinct_utterances
from live.meeting_references import has_local_material
from live.memory_learning_quality import (
    REVIEW_CONTEXT_RADIUS,
    REVIEW_INPUT_CHARS,
    REVIEW_MAX_FINAL_CUES,
)
from live.minutes_service import _question_has_local_material, verified_cards
from live.provider_settings import ProviderSettings
from live.store import LiveError, LiveStore, encode
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime


_SYNTH_MODEL_ENV = {
    "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
    "ZSJH_LIVE_MODEL_ENDPOINT": "http://127.0.0.1:1/v1",
    "ZSJH_LIVE_MODEL_NAME": "synth-r5-model",
    "ZSJH_LIVE_MODEL_API_KEY": "sk-synth-r5-fixture-key",
    "ZSJH_WB_MODEL_APPROVED": "true",
}


def _reference_review_segments(bm, ordered, candidate, revisions):
    """Pre-optimization reference implementation of _review_segments for bit-exact parity checks."""
    terms = list(dict.fromkeys(
        term for draft in candidate.get("topic_hints", [candidate["draft"]])
        for term in (draft.get("subject", ""), draft.get("key", ""), *draft.get("aliases", []))
        if term
    ))
    direct = set(candidate["segment_ids"])
    primary = {i for i, segment in enumerate(ordered) if segment["segment_id"] in direct}
    amendments = re.compile(
        r"改口|顺序反|前面说反|推翻|刚才.{0,28}(?:改|错|反|不算|最终)|"
        r"(?:前面|之前|原先).{0,28}(?:不再|作废|不用|改为|改成)|"
        r"(?:最终|实际).{0,20}(?:改为|改成)|更正一下"
    )
    first_evidence = min(primary, default=-1)
    manual = [
        revision for revision in revisions
        if revision["anchor"] in candidate.get("manual_anchors", [])
        or any(_has(word, revision["text"]) for word in terms)
    ]
    direct_anchors = {(kind, source) for kind, source, *_ in candidate.get("evidence_anchors", [])}
    cited = {i for i in primary if ("transcript", ordered[i]["segment_id"]) in direct_anchors}
    selected_manual = [revision for revision in manual if ("minutes", revision["anchor"]) in direct_anchors]
    used = sum(len(revision["text"]) for revision in selected_manual)
    if used > REVIEW_INPUT_CHARS:
        return None
    if primary:
        anchors = sorted(primary)
    else:
        anchors = [i for i, segment in enumerate(ordered)
                   if any(_has(term, segment["text"]) for term in terms)][:3]
    focused = set()
    for anchor in anchors:
        focused.update(range(max(0, anchor - REVIEW_CONTEXT_RADIUS),
                             min(len(ordered), anchor + REVIEW_CONTEXT_RADIUS + 1)))
    local_terms = {
        i for i, segment in enumerate(ordered)
        if any(_has(term, segment["text"]) for term in terms)
        and any(abs(i - anchor) <= REVIEW_CONTEXT_RADIUS * 3 for anchor in anchors)
    }
    cue_indices = [
        i for i, segment in enumerate(ordered)
        if i > first_evidence and (amendments.search(segment["text"]) or _FINAL_DECISION_CUE.search(segment["text"]))
    ]
    same_topic_cues = [i for i in cue_indices if any(_has(term, ordered[i]["text"]) for term in terms)]
    other_cues = [i for i in cue_indices if i not in same_topic_cues]
    tail = range(max(0, len(ordered) - REVIEW_CONTEXT_RADIUS), len(ordered))
    priorities = [
        *reversed(same_topic_cues[-REVIEW_MAX_FINAL_CUES:]), *sorted(cited, reverse=True), *sorted(primary),
        *sorted(focused | local_terms), *other_cues[-REVIEW_MAX_FINAL_CUES:], *tail,
    ]
    selected_indices = []
    for index in priorities:
        if index in selected_indices:
            continue
        length = len(ordered[index]["text"])
        if used + length <= REVIEW_INPUT_CHARS:
            selected_indices.append(index)
            used += length
    if not cited.issubset(selected_indices):
        return None
    if primary and not primary.intersection(selected_indices) and not selected_manual:
        return None
    if sum(len(segment["text"]) for segment in ordered) + sum(len(r["text"]) for r in manual) <= REVIEW_INPUT_CHARS:
        selected_indices = list(range(len(ordered)))
        used = sum(len(segment["text"]) for segment in ordered) + sum(len(r["text"]) for r in selected_manual)
    for revision in manual:
        if revision in selected_manual:
            continue
        length = len(revision["text"])
        if used + length <= REVIEW_INPUT_CHARS:
            selected_manual.append(revision)
            used += length
    result = [{**ordered[i], "id": n, "review_ordinal": i} for n, i in enumerate(sorted(selected_indices), 1)]
    result.extend(bm._manual_segment(revision, n) for n, revision in enumerate(selected_manual, len(result) + 1))
    return result


class _WakeEvent(threading.Event):
    """Timestamp the first worker callback, before the waiting test thread is rescheduled."""

    def set(self):
        if not self.is_set():
            self.received_at = time.perf_counter()
        super().set()


class Test50WHR5SchedulerQueuesBM(unittest.TestCase):
    @contextmanager
    def _expect_learning_wake(self, source, signal):
        # Exercise the real caller. Exclude its SQLite writes and response construction,
        # but include notification dispatch, scheduler latency and the actual worker probe.
        method = "notify" if isinstance(source, WorkbenchRuntime) else "_notify_work"
        notify = getattr(source, method)
        sent = []

        def record_dispatch(*args, **kwargs):
            if "learning" in kwargs.get("scopes", args):
                signal.clear()
                sent.append(time.perf_counter())
            return notify(*args, **kwargs)

        with patch.object(source, method, record_dispatch):
            yield
        self.assertEqual(len(sent), 1, "expected one explicit learning notification")
        self.assertTrue(signal.wait(timeout=0.5), "worker did not respond to learning notification")
        self.assertGreaterEqual(signal.received_at, sent[0])
        self.assertLess(signal.received_at - sent[0], 0.2)

    # ------------------------------------------------------------------
    # 1. WorkbenchRuntime scheduler wakeup + scoped throttle reset + no busy-spin
    # ------------------------------------------------------------------
    def test_runtime_scoped_notify_preserves_throttles_and_wakes_explicit_scopes(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-rt-") as tmp:
            root = Path(tmp)
            store = LiveStore(root / "state.sqlite3")
            wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            from live.meeting_ask import MeetingAsk
            ps = ProviderSettings(root / "providers.json")
            wb.provider_settings = ps
            wb.meeting_ask = MeetingAsk(wb, ps)
            wb.meeting_ask.sync_recipient()
            active_m = wb.create(owner, NewMeeting(title="防节流坍塌测试会", data_scope="synthetic"))
            rt = WorkbenchRuntime(wb)
            dummy_model = object.__new__(TextModel)
            dummy_model.config = ps.current.model
            dummy_model.close = lambda: None
            rt.model = dummy_model
            rt._recipient_for = lambda _svc, **_kw: "synth-recipient"

            audio_hit = _WakeEvent()
            reading_hit = _WakeEvent()
            learning_hit = _WakeEvent()
            armed = [False]
            counts = {"audio": 0, "reading": 0, "learning": 0}

            def fake_audio():
                if armed[0]:
                    counts["audio"] += 1
                    audio_hit.set()
                return None

            def fake_reading():
                if armed[0]:
                    counts["reading"] += 1
                    reading_hit.set()
                return False

            def fake_claim(_actor, _rec):
                if armed[0]:
                    counts["learning"] += 1
                    learning_hit.set()
                return None

            wb.next_audio_archive = fake_audio
            wb.next_audio_merge = lambda: None
            wb.publish_due_transcript_readings = fake_reading
            wb.business_memory.claim = fake_claim

            rt.start()
            try:
                time.sleep(0.15)
                # Confirm throttles were set in the future by the initial tick
                now_mono = time.monotonic()
                self.assertGreater(rt.next_audio_check, now_mono)
                self.assertGreater(rt.next_reading_check, now_mono)
                self.assertGreater(rt.next_learning_check, now_mono)

                # Generic notify() and repeated transcript.final utterances MUST NOT collapse 1s/3s throttles!
                rt.next_audio_check = time.monotonic() + 3.0
                rt.next_reading_check = time.monotonic() + 1.0
                rt.next_learning_check = time.monotonic() + 1.0
                saved_audio = rt.next_audio_check
                saved_reading = rt.next_reading_check
                saved_learning = rt.next_learning_check
                armed[0] = True
                rt.notify()
                for i in range(5):
                    wb.utterance(owner, active_m["id"], Utterance(segment_id=f"live-{i}", text=f"实时发言第{i}句。"))
                time.sleep(0.25)
                self.assertEqual(rt.next_audio_check, saved_audio, "transcript.final/notify collapsed next_audio_check")
                self.assertEqual(rt.next_reading_check, saved_reading, "transcript.final/notify collapsed next_reading_check")
                self.assertEqual(rt.next_learning_check, saved_learning, "transcript.final/notify collapsed next_learning_check")
                self.assertEqual(counts, {"audio": 0, "reading": 0, "learning": 0})

                # Scoped notify(scopes=("audio",)) resets ONLY audio and wakes promptly
                audio_hit.clear()
                t0 = time.perf_counter()
                rt.notify(scopes=("audio",))
                self.assertTrue(audio_hit.wait(timeout=0.5), "audio did not wake promptly")
                self.assertLess(audio_hit.received_at - t0, 0.2)
                self.assertEqual(counts["reading"], 0)
                self.assertEqual(counts["learning"], 0)

                # Scoped notify(scopes=("reading",)) resets ONLY reading and wakes promptly
                rt.next_audio_check = time.monotonic() + 3.0
                rt.next_learning_check = time.monotonic() + 1.0
                reading_hit.clear()
                t0 = time.perf_counter()
                rt.notify(scopes=("reading",))
                self.assertTrue(reading_hit.wait(timeout=0.5), "reading did not wake promptly")
                self.assertLess(reading_hit.received_at - t0, 0.2)
                self.assertEqual(counts["learning"], 0)

                # Scoped notify(scopes=("learning",)) resets ONLY learning and wakes promptly
                rt.next_audio_check = time.monotonic() + 3.0
                rt.next_reading_check = time.monotonic() + 1.0
                learning_hit.clear()
                t0 = time.perf_counter()
                rt.notify(scopes=("learning",))
                self.assertTrue(learning_hit.wait(timeout=0.5), "learning did not wake promptly")
                self.assertLess(learning_hit.received_at - t0, 0.2)

                # Explicit reset_throttles=True resets all three and dispatches immediately
                rt.next_audio_check = time.monotonic() + 3.0
                rt.next_reading_check = time.monotonic() + 1.0
                rt.next_learning_check = time.monotonic() + 1.0
                audio_hit.clear()
                reading_hit.clear()
                learning_hit.clear()
                t0 = time.perf_counter()
                rt.notify(reset_throttles=True)
                self.assertTrue(audio_hit.wait(timeout=0.5))
                self.assertTrue(reading_hit.wait(timeout=0.5))
                self.assertTrue(learning_hit.wait(timeout=0.5))
                for signal in (audio_hit, reading_hit, learning_hit):
                    self.assertLess(signal.received_at - t0, 0.2)

                # Without further notify(), idle loop must back off (no busy-spin)
                armed[0] = False
                wb.control(owner, active_m["id"], "end")
                ticks = [0]
                orig_tick = rt.tick
                rt.tick = lambda: (ticks.__setitem__(0, ticks[0] + 1), orig_tick())[1]
                time.sleep(0.15)
                before_ticks = ticks[0]
                time.sleep(1.2)
                self.assertLessEqual(ticks[0] - before_ticks, 4, "runtime loop busy-spun while idle")
            finally:
                rt.close()
                store.close()

    def test_failing_workers_do_not_busy_spin_and_explicit_callers_wake_scopes(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-nospin-") as tmp:
            root = Path(tmp)
            store = LiveStore(root / "state.sqlite3")
            wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            from live.meeting_ask import MeetingAsk
            ps = ProviderSettings(root / "providers.json")
            wb.provider_settings = ps
            wb.meeting_ask = MeetingAsk(wb, ps)
            wb.meeting_ask.sync_recipient()
            m = wb.create(owner, NewMeeting(title="失败防空转测试会", data_scope="synthetic"))
            wb.utterance(owner, m["id"], Utterance(segment_id="s1", text="用于验证失败任务不空转。"))
            wb.control(owner, m["id"], "end")

            rt = WorkbenchRuntime(wb)
            dummy_model = object.__new__(TextModel)
            dummy_model.config = ps.current.model
            dummy_model.close = lambda: None
            rt.model = dummy_model
            rt._recipient_for = lambda _svc, **_kw: "synth-rec"

            # (a) Learning worker returning False (error) must NOT clear next_learning_check or busy-spin
            learn_attempts = [0]
            learn_started = threading.Event()

            def always_claim(_actor, _rec):
                learn_attempts[0] += 1
                learn_started.set()
                return {"meeting_id": m["id"], "recipient_id": "synth-rec", "before": [], "segments": [], "after": []}

            wb.business_memory.claim = always_claim
            wb.business_memory.finish = lambda *_a, **_kw: False
            rt._learn = lambda *_a: False
            wb.next_audio_archive = lambda: None
            wb.next_audio_merge = lambda: None

            rt.start()
            try:
                self.assertTrue(learn_started.wait(timeout=0.5))
                time.sleep(0.45)
                self.assertEqual(learn_attempts[0], 1, f"failing learning worker busy-spun ({learn_attempts[0]} claims)")
                self.assertGreater(rt.next_learning_check, time.monotonic())

                # (b) Learning worker raising RuntimeError without advancing cursor must NOT busy-spin
                learn_attempts[0] = 0
                learn_started.clear()

                def crashing_learn(*_args):
                    raise RuntimeError("synthetic worker crash without advancing cursor")

                rt._learn = crashing_learn
                rt.notify(scopes=("learning",))
                self.assertTrue(learn_started.wait(timeout=0.5))
                time.sleep(0.45)
                self.assertEqual(learn_attempts[0], 1, f"crashing learning worker busy-spun ({learn_attempts[0]} claims)")
                self.assertGreater(rt.next_learning_check, time.monotonic())

                # (c) Audio archive worker raising RuntimeError without changing archive_state must NOT busy-spin
                wb.business_memory.claim = lambda *_a: None
                audio_attempts = [0]
                audio_started = threading.Event()

                def always_audio():
                    audio_attempts[0] += 1
                    audio_started.set()
                    return (m["id"], "ep1:microphone")

                wb.next_audio_archive = always_audio
                wb.archive_recording = lambda *_a: (_ for _ in ()).throw(RuntimeError("synthetic audio crash"))
                rt._fail_unhandled_audio_archive = lambda *_a: None  # Simulate cursor/state not advancing
                rt.notify(scopes=("audio",))
                self.assertTrue(audio_started.wait(timeout=0.5))
                time.sleep(0.45)
                self.assertEqual(audio_attempts[0], 1, f"crashing audio worker busy-spun ({audio_attempts[0]} runs)")
                self.assertGreater(rt.next_audio_check, time.monotonic())
            finally:
                rt.close()
                store.close()

    def test_caught_refiner_failures_back_off_before_reclaiming_the_same_work(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LiveStore(root / "state.sqlite3")
        self.addCleanup(store.close)
        store.seed(fixture=True)
        wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
        runtime = WorkbenchRuntime(wb, model=object(), error_backoff_seconds=10)
        self.addCleanup(runtime.close)
        for failure in (LiveError("synthetic stale lease", 409), OSError("synthetic write failure")):
            with self.subTest(failure=type(failure).__name__), \
                 patch.object(wb, "refiner_work", return_value={"cursor": 1}) as claim, \
                 patch.object(wb, "apply_transcript_refinements", side_effect=failure):
                runtime.next_refiner_check = 0
                runtime.tick()
                runtime.refiner_job.result(timeout=2)
                runtime.tick()
                self.assertEqual(claim.call_count, 1)
                self.assertGreater(runtime.next_refiner_check, time.monotonic())

    def test_configure_wakes_only_after_the_caller_commits(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-commit-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "state.sqlite3")) as store:
                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
                owner = store.authenticate(store.seed(fixture=True)["members"][0]["token"])
                notified = []
                wb.on_work_available = lambda *, scopes: notified.append(scopes)
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    with store.transaction() as db:
                        wb.business_memory.configure(owner, "synth", True, connection=db, include_view=False)
                        raise RuntimeError("rollback")
                self.assertEqual(notified, [], "rolled-back configuration woke the worker")
                with store.transaction() as db:
                    wb.business_memory.configure(owner, "synth", True, connection=db, include_view=False)
                    self.assertEqual(notified, [], "notification preceded the caller's commit")
                self.assertEqual(notified, [("learning",)])

    def test_failed_inflight_worker_preserves_one_explicit_wake(self):
        from live.meeting_ask import MeetingAsk
        with tempfile.TemporaryDirectory(prefix="vera-r5-inflight-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "state.sqlite3")) as store:
                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
                store.seed(fixture=True)
                wb.provider_settings = ProviderSettings(root / "providers.json")
                wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
                wb.business_memory.finish = lambda *_args, **_kwargs: False
                for kind in ("learning", "audio_archive", "audio_merge"):
                    scope = "learning" if kind == "learning" else "audio"
                    for crash in (False, True):
                        with self.subTest(kind=kind, crash=crash), closing(WorkbenchRuntime(wb)) as rt:
                            entered, release = threading.Event(), threading.Event()
                            claims = []

                            def claim(*_args):
                                claims.append(scope)
                                if len(claims) == 1:
                                    if kind == "audio_archive":
                                        return ("synthetic", "mic")
                                    if kind == "audio_merge":
                                        return "synthetic"
                                    return {"meeting_id": "synthetic", "recipient_id": "synth"}

                            def fail(*_args):
                                entered.set()
                                release.wait(timeout=2)
                                if crash:
                                    raise RuntimeError("synthetic failure")
                                return False

                            wb.next_audio_archive = claim if kind == "audio_archive" else lambda: None
                            wb.next_audio_merge = claim if kind == "audio_merge" else lambda: None
                            wb.archive_recording = fail
                            wb.merge_meeting_audio = fail
                            rt._fail_unhandled_audio_archive = lambda *_args: None
                            rt._fail_unhandled_audio_merge = lambda *_args: None
                            if scope == "learning":
                                rt.model = object.__new__(TextModel)
                                rt.model.config = wb.provider_settings.current.model
                                rt.model.close = lambda: None
                                rt._recipient_for = lambda *_args: "synth"
                                wb.business_memory.claim = claim
                                rt._learn = fail
                            rt.tick()
                            job = rt.learning_job if scope == "learning" else rt.audio_job
                            try:
                                self.assertTrue(entered.wait(timeout=1))
                                rt.notify(scopes=(scope,))
                                self.assertTrue(rt.wake_event.is_set())
                                rt.wake_event.clear()
                                rt.tick()  # consume the notification while the old worker is still busy
                                self.assertEqual(claims, [scope])
                            finally:
                                release.set()
                            if crash:
                                with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                                    job.result(timeout=2)
                                if scope == "learning":
                                    # The worker can fail between _reap_workers() and _tick_learning().
                                    # Keep the wake until the local failure is persisted on the next tick.
                                    rt._tick_learning()
                                    self.assertEqual(claims, [scope], "claimed before persisting the failed job")
                            else:
                                self.assertFalse(job.result(timeout=2))
                            self.assertTrue(rt.wake_event.wait(timeout=1), "completion did not wake the scheduler")
                            rt.wake_event.clear()
                            rt.tick()
                            self.assertEqual(claims, [scope, scope], "worker failure erased an explicit wake")
                            rt.notify()
                            rt.tick()
                            self.assertEqual(claims, [scope, scope], "generic wake retried throttled work")

    def test_tick_learning_clears_next_learning_check_only_on_success_and_explicit_wakes(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-learn-cfg-") as tmp:
            root = Path(tmp)
            store = LiveStore(root / "state.sqlite3")
            wb = Workbench(store, root / "meetings", capabilities={"model_enabled": False})
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            m = wb.create(owner, NewMeeting(title="唤醒测试会", data_scope="synthetic"))
            wb.utterance(owner, m["id"], Utterance(segment_id="s1", text="需要核对公开参数。"))
            wb.control(owner, m["id"], "end")

            rt = WorkbenchRuntime(wb)
            cfg_woke = _WakeEvent()
            perm_woke = _WakeEvent()
            learn_woke = _WakeEvent()
            mode = ["idle"]
            idle = threading.Event()
            real_wait = rt.wake_event.wait

            def observe_wait(timeout=None):
                if timeout is not None and timeout >= 1.0 and not rt.wake_event.is_set():
                    idle.set()
                return real_wait(timeout)

            def spy_summary(_actor):
                if mode[0] == "cfg":
                    cfg_woke.set()
                return None

            def spy_coord(_actor, lane=None):
                if mode[0] == "perm" and lane == "realtime":
                    perm_woke.set()
                return None

            wb.summary_work = spy_summary
            wb.coordinator_work = spy_coord
            rt.wake_event.wait = observe_wait
            rt.start()
            try:
                self.assertTrue(idle.wait(5), "scheduler never reached a long idle wait")
                idle.clear()

                # install_configuration() must wake immediately and reset learning throttle (not audio/reading)
                rt.next_audio_check = time.monotonic() + 3.0
                rt.next_reading_check = time.monotonic() + 1.0
                rt.next_learning_check = time.monotonic() + 1.0
                saved_audio, saved_reading = rt.next_audio_check, rt.next_reading_check
                mode[0] = "cfg"
                with self._expect_learning_wake(rt, cfg_woke):
                    rt.install_configuration((object(), None), {"model_enabled": True})
                self.assertEqual(rt.next_audio_check, saved_audio)
                self.assertEqual(rt.next_reading_check, saved_reading)

                from live.meeting_ask import MeetingAsk
                ps = ProviderSettings(root / "providers.json")
                wb.provider_settings = ps
                wb.meeting_ask = MeetingAsk(wb, ps)
                wb.meeting_ask.sync_recipient()
                # Let idle_wait back off again, then permissions() must wake immediately
                mode[0] = "idle"
                self.assertTrue(idle.wait(5), "scheduler did not return to idle")
                mode[0] = "perm"
                with self._expect_learning_wake(wb, perm_woke):
                    wb.permissions(owner, m["id"], MeetingPermissions(model=True, search=False, auto_search=False))

                # Verify explicit business_memory configure/backfill/control_learning wake learning immediately
                rec_id = wb.meeting_ask.current_recipient()["recipient_id"]
                dummy_model = object.__new__(TextModel)
                dummy_model.config = ps.current.model
                dummy_model.close = lambda: None
                rt.model = dummy_model
                rt._recipient_for = lambda _svc, **_kw: rec_id

                def spy_claim(_a, _r):
                    if mode[0] == "learn":
                        learn_woke.set()
                    return None

                wb.business_memory.claim = spy_claim
                mode[0] = "learn"
                rt.next_learning_check = time.monotonic() + 10.0
                with self._expect_learning_wake(wb, learn_woke):
                    wb.business_memory.configure(owner, rec_id, True, realtime=True, history=True, artifact_contract=1)

                rt.next_learning_check = time.monotonic() + 10.0
                with self._expect_learning_wake(wb, learn_woke):
                    wb.business_memory.backfill(owner, rec_id, [m["id"]])

                wb.business_memory.control_learning(owner, rec_id, "pause")
                rt.next_learning_check = time.monotonic() + 10.0
                with self._expect_learning_wake(wb, learn_woke):
                    wb.business_memory.control_learning(owner, rec_id, "resume")
            finally:
                rt.close()

            # Direct unit check: _tick_learning() clears next_learning_check ONLY after _learn returns True (not on submit or False)
            rt2 = WorkbenchRuntime(wb)
            try:
                rt2.model = dummy_model
                rt2._recipient_for = lambda _svc, **_kw: rec_id
                gate = threading.Event()
                wb.business_memory.claim = lambda _a, _r: {"meeting_id": m["id"], "recipient_id": rec_id, "before": [], "segments": [], "after": []}
                rt2._learn = lambda *_args: (gate.wait(timeout=2), True)[1]
                rt2.next_learning_check = 0
                self.assertTrue(rt2._tick_learning())
                self.assertGreater(rt2.next_learning_check, time.monotonic(), "must not zero next_learning_check before success")
                gate.set()
                self.assertTrue(rt2.learning_job.result(timeout=5))
                self.assertEqual(rt2.next_learning_check, 0, "must clear next_learning_check after successful advance")

                # On error (False), next_learning_check stays throttled in the future
                rt2._learn = lambda *_args: False
                rt2.next_learning_check = 0
                self.assertTrue(rt2._tick_learning())
                self.assertFalse(rt2.learning_job.result(timeout=5))
                self.assertGreater(rt2.next_learning_check, time.monotonic())
            finally:
                rt2.close()
                store.close()

    # ------------------------------------------------------------------
    # 2. Bounded catch-up queues: refiner_work() & coordinator_work()
    # ------------------------------------------------------------------
    def test_refiner_and_coordinator_catchup_edge_cases_and_parity(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-queues-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {
                        "model_enabled": True,
                        "search_enabled": False,
                        "debounce_seconds": 0,
                        "live_asr_refinement": True,
                    },
                })
            wb = app.extensions["workbench"]
            store = wb.store
            self.addCleanup(store.close)
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            agent = store.authenticate(seed["members"][3]["token"])

            m = wb.create(
                owner,
                NewMeeting(
                    title="队列边界测试会",
                    data_scope="real",
                    permissions=MeetingPermissions(model=True, search=False, auto_search=False),
                ),
            )
            mid = m["id"]
            now = time.time() - 600.0
            with store.transaction() as db:
                md = store._get(db, "wb_meeting", mid)
                rows = []
                for i in range(1, 201):
                    sid = f"seg-{i:04d}"
                    src = "microphone" if i % 2 == 1 else "system"
                    # Every 10th segment is short filler (<4 chars); every 40th is a bleed duplicate of i-1
                    if i % 10 == 0:
                        txt = "好的"
                    elif i % 40 == 2 and i > 2:
                        txt = f"双通道完全相同的会议串音检验测试句第{i - 1:04d}条。"
                    elif i % 40 == 1:
                        txt = f"双通道完全相同的会议串音检验测试句第{i:04d}条。"
                    else:
                        txt = f"第{i:04d}句合成会议讨论内容，用于验证追赶顺序一致性。"
                    start_ms = ((i - 1) if (i % 40 == 2 and i > 2) else i) * 3000
                    rows.append((
                        "wb_segment",
                        f"{mid}:{sid}",
                        encode({
                            "id": sid, "segment_id": sid, "meeting_id": mid,
                            "type": "transcript.final", "source": src, "capture_epoch": "ep1",
                            "stream_id": f"{src}-ep1", "revision": 1, "acoustic_revision": 1,
                            "event_seq": i, "audio_start_ms": start_ms, "audio_end_ms": start_ms + 2800,
                            "text": txt, "received_at": now + i * 0.1, "first_received_at": now + i * 0.1,
                            "provider": "apple_local",
                        }),
                    ))
                db.executemany("INSERT INTO records VALUES(?,?,?)", rows)
                md.update(semantic_seq=200, coordinator_state="pending", coordinator_cursor=0, refiner_cursor=0, pending_since=now)
                store._put(db, "wb_meeting", mid, md)

            # 2a. Fresh (<15s) pending_refinement at tail MUST hold refiner_work even when cursor=0!
            with store.transaction() as db:
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg["asr_state"] = "pending_refinement"
                tail_seg["received_at"] = time.time() - 2.0
                tail_seg["first_received_at"] = tail_seg["received_at"]
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)
            self.assertIsNone(wb.refiner_work(agent))

            # 2a-bis. >32 fresh segments arriving within 15s MUST NOT miss a <15s pending_refinement segment beyond tail-32!
            fresh_base = time.time() - 4.0
            with store.transaction() as db:
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg.pop("asr_state", None)
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)
                for j in range(156, 201):
                    s_row = store._get(db, "wb_segment", f"{mid}:seg-{j:04d}")
                    s_row["received_at"] = fresh_base + (j - 156) * 0.05
                    s_row["first_received_at"] = s_row["received_at"]
                    if j == 158:  # 42 segments behind tail -> outside first 32-row page
                        s_row["asr_state"] = "pending_refinement"
                    store._put(db, "wb_segment", f"{mid}:seg-{j:04d}", s_row)
            self.assertIsNone(wb.refiner_work(agent))

            # Clear fresh pending_refinement & restore timestamps -> refiner_work drains all 180 eligible segments
            with store.transaction() as db:
                for j in range(156, 201):
                    s_row = store._get(db, "wb_segment", f"{mid}:seg-{j:04d}")
                    s_row.pop("asr_state", None)
                    s_row["received_at"] = now + j * 0.1
                    s_row["first_received_at"] = now + j * 0.1
                    store._put(db, "wb_segment", f"{mid}:seg-{j:04d}", s_row)

            seen_refiner = []
            while True:
                w = wb.refiner_work(agent)
                if w is None:
                    break
                self.assertLessEqual(len(w["segments"]), 3)
                seen_refiner.extend(s["id"] for s in w["segments"])
                with store.transaction() as db:
                    md = store._get(db, "wb_meeting", mid)
                    md["refiner_cursor"] = max(md.get("refiner_cursor", 0), w["cursor"])
                    store._put(db, "wb_meeting", mid, md)
            expected_refiner = [f"seg-{i:04d}" for i in range(1, 201) if i % 10 != 0]
            self.assertEqual(seen_refiner, expected_refiner)
            # Final call skips trailing ineligible seg-0200 and advances refiner_cursor to 200
            with store.read_transaction() as db:
                self.assertEqual(store._get(db, "wb_meeting", mid)["refiner_cursor"], 200)

            # 2b. Active-meeting debounce must still observe fresh tail segment when has_more_unread=True
            wb.capabilities["debounce_seconds"] = 2.0
            with store.transaction() as db:
                md = store._get(db, "wb_meeting", mid)
                md["pending_since"] = time.time() - 0.1
                store._put(db, "wb_meeting", mid, md)
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg["received_at"] = time.time() - 0.1
                tail_seg["first_received_at"] = tail_seg["received_at"]
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)
            self.assertIsNone(wb.coordinator_work(agent, lane="realtime"))

            # Disable debounce and drain coordinator_work; verify bleed duplicates dropped identically to full distinct_utterances
            wb.capabilities["debounce_seconds"] = 0
            with store.read_transaction() as db:
                all_segs = [
                    json.loads(r[0]) for r in db.execute(
                        """SELECT s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final' AND sm.transcript_disputed=0
                           ORDER BY sm.event_seq ASC""",
                        (mid,),
                    )
                ]
            expected_kept_ids = {s["id"] for s in distinct_utterances(all_segs)}

            coord_new_ids = []
            prev_cursor = 0
            while True:
                w = wb.coordinator_work(agent, lane="realtime")
                if w is None:
                    break
                coord_new_ids.extend(s["id"] for s in w["segments"] if s["event_seq"] > prev_cursor)
                prev_cursor = w["cursor"]
                with store.transaction() as db:
                    md = store._get(db, "wb_meeting", mid)
                    md["coordinator_cursor"] = w["cursor"]
                    md["coordinator_state"] = "pending" if md["semantic_seq"] > w["cursor"] else "idle"
                    store._put(db, "wb_meeting", mid, md)
            self.assertEqual(set(coord_new_ids), expected_kept_ids)
            self.assertEqual(prev_cursor, 200)

    # ------------------------------------------------------------------
    # 3. _review_segments() exact bit-for-bit parity (including precomputed index)
    # ------------------------------------------------------------------
    def test_review_segments_exact_parity_normal_summary_only_and_full_fit(self):
        ordered = []
        for i in range(1500):
            if i % 300 == 250:
                txt = f"第{i}句：前面说反了，最终确认星河网关（ＮＲＴ）灰度阈值改为千分之五，大家照办。"
            elif i % 250 == 100:
                txt = f"第{i}句：刚才改口了，就按新方案执行验收流程。"
            elif i % 40 == 7:
                txt = f"第{i}句：讨论星河网关 nrt 模块上线口径与参数。"
            else:
                txt = f"第{i}句：常规过程讨论记录与排期同步。"
            ordered.append({"segment_id": f"seg-{i:04d}", "text": txt, "event_seq": i + 1})

        revisions = [
            {"anchor": "rev-1", "text": "修订说明：星河网关（NRT）按千分之五灰度。", "revision": 1},
            {"anchor": "rev-2", "text": "其他无关纪要条目。", "revision": 1},
        ]
        candidates = [
            {
                "segment_ids": ["seg-0120", "seg-0122"],
                "evidence_anchors": [("transcript", "seg-0120", 0, 8)],
                "manual_anchors": ["rev-1"],
                "draft": {"subject": "星河网关", "key": "灰度阈值", "aliases": ["ＮＲＴ"]},
                "topic_hints": [{"subject": "星河网关", "key": "灰度阈值", "aliases": ["ＮＲＴ"]}],
            },
            # Summary-only candidate (primary empty)
            {
                "segment_ids": [],
                "evidence_anchors": [],
                "manual_anchors": ["rev-1"],
                "draft": {"subject": "星河网关", "key": "灰度阈值", "aliases": ["nrt"]},
                "topic_hints": [{"subject": "星河网关", "key": "灰度阈值", "aliases": ["nrt"]}],
            },
            # Candidate with no matching terms
            {
                "segment_ids": ["seg-0500"],
                "evidence_anchors": [("transcript", "seg-0500", 0, 5)],
                "manual_anchors": [],
                "draft": {"subject": "不存在模块XYZ", "key": "不存在键", "aliases": []},
                "topic_hints": [{"subject": "不存在模块XYZ", "key": "不存在键", "aliases": []}],
            },
        ]
        bm = object.__new__(BusinessMemory)
        precomputed = bm._build_review_index(ordered)
        for cand in candidates:
            ref = _reference_review_segments(bm, ordered, cand, revisions)
            direct = bm._review_segments(ordered, cand, revisions)
            indexed = bm._review_segments(ordered, cand, revisions, _precomputed=precomputed)
            self.assertEqual(direct, ref)
            self.assertEqual(indexed, ref)

        # Short meeting where full ordered + manual fits inside REVIEW_INPUT_CHARS
        short_ordered = ordered[:12]
        short_cand = {
            "segment_ids": ["seg-0007"],
            "evidence_anchors": [("transcript", "seg-0007", 0, 5)],
            "manual_anchors": ["rev-1"],
            "draft": {"subject": "星河网关", "key": "上线口径", "aliases": ["nrt"]},
            "topic_hints": [{"subject": "星河网关", "key": "上线口径", "aliases": ["nrt"]}],
        }
        ref_short = _reference_review_segments(bm, short_ordered, short_cand, revisions)
        self.assertEqual(bm._review_segments(short_ordered, short_cand, revisions), ref_short)
        self.assertEqual(
            bm._review_segments(short_ordered, short_cand, revisions, _precomputed=bm._build_review_index(short_ordered)),
            ref_short,
        )

    # ------------------------------------------------------------------
    # 4. BusinessMemory O(1) hot GET bytes + single-_view routes + trigger fallback
    # ------------------------------------------------------------------
    def test_bm_hot_json_bytes_single_view_routes_and_trigger_drop_fallback(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-bm-routes-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False},
                })
            wb = app.extensions["workbench"]
            store = wb.store
            bm = wb.business_memory
            self.addCleanup(store.close)
            client = app.test_client()
            seed = store.seed(fixture=True)
            owner_tok = seed["members"][0]["token"]
            owner = store.authenticate(owner_tok)
            headers = {"Authorization": f"Bearer {owner_tok}"}
            rec_id = wb.meeting_ask.current_recipient()["recipient_id"]

            # Seed 10 ended meetings
            mids = []
            for i in range(10):
                m = wb.create(owner, NewMeeting(title=f"记忆路由会{i}", data_scope="synthetic"))
                wb.utterance(owner, m["id"], Utterance(segment_id="s1", text=f"记忆测试内容第{i}场，长度足够用于统计。"))
                wb.control(owner, m["id"], "end")
                mids.append(m["id"])

            # Verify configure/backfill/control_learning routes each call _view() ONLY ONCE!
            view_calls = [0]
            orig_view = bm._view

            def counting_view(*args, **kwargs):
                view_calls[0] += 1
                return orig_view(*args, **kwargs)

            with patch.object(bm, "_view", side_effect=counting_view):
                view_calls[0] = 0
                r_cfg = client.put(
                    "/live/v2/settings/business-memory",
                    headers=headers,
                    json={"recipient_id": rec_id, "enabled": True, "realtime": True, "history": True, "artifact_contract": 1},
                )
                self.assertEqual(r_cfg.status_code, 200)
                self.assertEqual(view_calls[0], 1, "PUT configure called _view more than once")

                view_calls[0] = 0
                r_bf = client.post(
                    "/live/v2/settings/business-memory/backfill",
                    headers=headers,
                    json={"recipient_id": rec_id, "meeting_ids": mids[:5]},
                )
                self.assertEqual(r_bf.status_code, 200)
                self.assertEqual(view_calls[0], 1, "POST backfill called _view more than once")
                self.assertEqual(sum(1 for s in r_bf.get_json()["sources"] if s["status"] == "queued"), 5)

                view_calls[0] = 0
                r_pause = client.post(
                    "/live/v2/settings/business-memory/learning",
                    headers=headers,
                    json={"recipient_id": rec_id, "action": "pause"},
                )
                self.assertEqual(r_pause.status_code, 200)
                self.assertEqual(view_calls[0], 1, "POST learning control called _view more than once")
                self.assertTrue(r_pause.get_json()["learning_paused"])

            # Hot GET must NOT scan wb_segment_meta (_view_segment_stats) and must match settings() JSON exactly!
            expected_dict = bm.settings(owner, rec_id)
            with patch.object(BusinessMemory, "_view_segment_stats", side_effect=AssertionError("hot GET must not scan wb_segment_meta")):
                r_hot = client.get("/live/v2/settings/business-memory", headers=headers)
            self.assertEqual(r_hot.status_code, 200)
            self.assertIn("ETag", r_hot.headers)
            hot_json = r_hot.get_json()
            for k, v in expected_dict.items():
                self.assertEqual(hot_json[k], v)
            self.assertEqual(hot_json["recipient"]["recipient_id"], rec_id)
            self.assertTrue(hot_json["model_enabled"])

            # ETag 304 still works
            r_304 = client.get(
                "/live/v2/settings/business-memory",
                headers={**headers, "If-None-Match": r_hot.headers["ETag"]},
            )
            self.assertEqual(r_304.status_code, 304)

            # Unrelated writes (interim segment, wb_question) keep hot GET zero-scan
            with store.transaction() as db:
                store._put(db, "wb_segment", f"{mids[0]}:interim-1", {
                    "id": "interim-1", "meeting_id": mids[0], "segment_id": "interim-1",
                    "type": "transcript.interim", "revision": 1, "text": "草稿", "event_seq": 99,
                })
                store._put(db, "wb_question", "q-unrel", {
                    "id": "q-unrel", "meeting_id": mids[0], "title": "无关问题",
                    "state": "queued", "origin": "manual", "created_at": 1.0, "updated_at": 1.0,
                })
            with patch.object(BusinessMemory, "_view_segment_stats", side_effect=AssertionError("interim write must not miss seg_epoch")):
                r_hot2 = client.get("/live/v2/settings/business-memory", headers=headers)
            self.assertEqual(r_hot2.status_code, 200)

            # N-1 trigger drop fallback: dropping trg_bm_seg_epoch_upd MUST bypass cache on subsequent local segment write!
            with closing(sqlite3.connect(store.path)) as ext, ext:
                ext.execute("DROP TRIGGER trg_bm_seg_epoch_upd")
            # Warm read after external trigger drop (must not cache because trigger is missing)
            before_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            with store.transaction() as db:
                seg = next(s for s in store._all_by_meeting(db, "wb_segment", mids[0]) if s.get("type") == "transcript.final")
                seg["text"] = seg["text"] + "新增十个汉字的追改内容。"
                store._put(db, "wb_segment", f"{mids[0]}:{seg['id']}", seg)
            after_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            self.assertGreater(after_chars, before_chars)

    # ------------------------------------------------------------------
    # 5. minutes_service.verified_cards() shallow local-material parity
    # ------------------------------------------------------------------
    def test_verified_cards_shallow_local_material_exact_parity(self):
        seg = {
            "id": "s1", "revision": 1, "text": "核对公开标准要求。", "source": "microphone",
            "audio_start_ms": 0, "audio_end_ms": 2000, "capture_epoch": "ep1", "transcript_disputed": False,
        }
        base = {
            "id": "q-base", "project_id": "p", "meeting_id": "m", "version": 1, "generation": 1,
            "state": "completed", "basis_stale": False, "evidence_need": "public",
            "detection_context": "meeting", "answer_context": "no_memory", "memory_used": None,
            "title": "公开标准", "source_refs": [{"segment_id": "s1", "revision": 1}],
            "transcript_dependencies": [{"segment_id": "s1", "revision": 1}],
            "history": [],
            "result": {
                "evidence_status": "supported",
                "brief": {
                    "short_answer": "核对完成", "caveat": "注意版本",
                    "key_points": [{"text": "要点", "kind": "fact", "claim_indices": [0]}],
                },
                "claims": [{"source_id": "src-1", "text": "公开条款", "quote": "原文"}],
                "sources": [{
                    "id": "src-1", "url": "https://example.org/spec", "title": "标准页",
                    "read_status": "read", "content_hash": "a" * 64, "retrieved_at": "2026-12-23T01:02:03Z",
                }],
            },
        }
        traps = [
            {**base, "id": "t-top-local", "local_material_only": True},
            {**base, "id": "t-top-refdocs", "reference_documents": ["local.md"]},
            {**base, "id": "t-top-vault", "vault_lineage": {}},
            {**base, "id": "t-top-docid", "doc_id": "local-123"},
            {**base, "id": "t-top-nested-unknown", "batch": [{"replay": {"vault_id": "v1"}}]},
            {**base, "id": "t-res-vault", "result": {**base["result"], "vault_context": {}}},
            {**base, "id": "t-src-vault", "result": {**base["result"], "sources": [{**base["result"]["sources"][0], "kind": "vault_passage"}]}},
            {**base, "id": "t-claim-doc", "result": {**base["result"], "claims": [{"evidence_kind": "reference_doc"}]}},
            {**base, "id": "t-kp-vault", "result": {**base["result"], "brief": {**base["result"]["brief"], "key_points": [{"kind": "vault_derived"}]}}},
            {**base, "id": "t-ref-doc", "source_refs": [{"segment_id": "s1", "revision": 1, "anchor_kind": "document"}]},
            {**base, "id": "t-hist-vault", "history": [{"version": 1, "result": {"vault_lineage": {"block_id": "b1"}}}]},
            # Re-verified question: top-level meeting_evidence cleared, history[0]["result"]["meeting_evidence"] tainted!
            {
                **base,
                "id": "t-hist-me-vault",
                "result": {**base["result"], "meeting_evidence": []},
                "history": [{"version": 1, "result": {"meeting_evidence": [{"vault_id": "v-hist-1"}]}}],
            },
            {
                **base,
                "id": "t-hist-me-refdoc",
                "result": {**base["result"], "meeting_evidence": None},
                "history": [{"version": 1, "result": {"meeting_evidence": [{"doc_id": "local-hist-2"}]}}],
            },
            # Adversarial nested containers inside whitelisted keys
            {**base, "id": "t-q-whitelisted-dict", "error": {"vault_id": "v-err"}},
            {**base, "id": "t-res-whitelisted-dict", "result": {**base["result"], "answer": {"vault_lineage": {}}}},
            {**base, "id": "t-res-sources-dict", "result": {**base["result"], "sources": {"k": {"vault_id": "v-src-dict"}}}},
            {**base, "id": "t-src-nested-val", "result": {**base["result"], "sources": [{**base["result"]["sources"][0], "text": {"doc_id": "ref-nested"}}]}},
            {**base, "id": "t-clm-nested-val", "result": {**base["result"], "claims": [{**base["result"]["claims"][0], "quote": {"local_material_only": True}}]}},
            {**base, "id": "t-brief-nested-val", "result": {**base["result"], "brief": {**base["result"]["brief"], "short_answer": {"vault_context": {}}}}},
            {**base, "id": "t-kp-claim-idx-dict", "result": {**base["result"], "brief": {**base["result"]["brief"], "key_points": [{"text": "要点", "kind": "fact", "claim_indices": [0, {"vault_id": "v-kp"}]}]}}},
            {**base, "id": "t-hist-whitelisted-title", "history": [{"version": 1, "title": {"reference_documents": ["secret.md"]}, "result": None}]},
            {**base, "id": "t-ref-nested-source", "source_refs": [{"segment_id": "s1", "revision": 1, "source": {"vault_id": "v-ref"}}]},
            {**base, "id": "t-unsafe-url", "result": {**base["result"], "sources": [{**base["result"]["sources"][0], "url": "https://example.org/bad\nurl"}]}},
        ]
        malformed_refs = [
            {**base, "id": "t-ref-nested-quote", "source_refs": [{"segment_id": "s1", "revision": 1, "quote": {"vault_id": "v-ref"}}]},
            {**base, "id": "t-source-refs-dict", "source_refs": {"a": {"vault_id": "v-refs-dict"}}},
            {**base, "id": "t-deps-not-a-list", "transcript_dependencies": 42},
            {**base, "id": "t-segment-id-not-a-string", "source_refs": [{"segment_id": ["s1"], "revision": 1}]},
            {**base, "id": "t-deps-not-refs", "transcript_dependencies": ["s1"]},
            {**base, "id": "t-invalid-brief", "result": {**base["result"], "brief": ["legacy"]}},
            {**base, "id": "t-invalid-sources", "result": {**base["result"], "sources": ["legacy"]}},
        ]
        # Verify exact parity between _question_has_local_material and has_local_material on every case
        for case in (base, *traps, *malformed_refs):
            expected = has_local_material(case)
            self.assertEqual(
                _question_has_local_material(case, has_local_material),
                expected,
                f"mismatch on {case['id']}",
            )
            if case["id"] in {"t-hist-me-vault", "t-hist-me-refdoc"}:
                self.assertTrue(expected, f"{case['id']} must be flagged as local material")

        class _App:
            def _items(self, *_args):
                return [base, *traps, *malformed_refs]

        cards = verified_cards(_App(), None, {"project_id": "p", "id": "m"}, [seg])
        # Only `base` (supported) and `t-unsafe-url` (disputed, unsafe URL dropped) should remain
        self.assertEqual(len(cards), 2)
        statuses = {c["status"]: c for c in cards}
        self.assertIn("stated", statuses)
        self.assertIn("disputed", statuses)
        self.assertEqual(statuses["disputed"]["verified_sources"], [])

    # ------------------------------------------------------------------
    # 6. 4 Harsh Conditions: Slow LLM concurrency + Low cache + Rollback isolation
    # ------------------------------------------------------------------
    def test_four_harsh_conditions_slow_workers_low_cache_and_rollback(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-harsh-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False, "debounce_seconds": 0},
                })
            wb = app.extensions["workbench"]
            store = wb.store
            bm = wb.business_memory
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            rec_id = wb.meeting_ask.current_recipient()["recipient_id"]
            bm.configure(owner, rec_id, True, realtime=True, history=True, artifact_contract=1)

            # Create 30 meetings so we exercise batch IN backfill + constrained PRAGMA cache_size=-256
            mids = []
            for i in range(30):
                m = wb.create(owner, NewMeeting(title=f"严苛环境会{i}", data_scope="synthetic"))
                wb.utterance(owner, m["id"], Utterance(segment_id="s1", text=f"严苛测试内容第{i}场发言。"))
                wb.control(owner, m["id"], "end")
                mids.append(m["id"])

            # (a) Constrained device: PRAGMA cache_size=-256 + SQL query count ceiling on hot settings_json
            bm.settings(owner, rec_id)  # warm
            with store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-256")
                sql_count = [0]
                db.set_trace_callback(lambda _sql: sql_count.__setitem__(0, sql_count[0] + 1))
                try:
                    raw_bytes, ask_avail = bm._view(
                        db, seed["project_id"], rec_id,
                        expected_version=store.sync_external_version(), raw_json_out=True,
                    )
                finally:
                    db.set_trace_callback(None)
            self.assertLessEqual(sql_count[0], 2, f"hot _view executed {sql_count[0]} SQL statements")
            self.assertIsInstance(raw_bytes, bytes)
            self.assertEqual(len(json.loads(raw_bytes)["sources"]), 30)

            # (b) Mid-flight disconnect / aborted transaction rollback MUST leave zero cache pollution
            class _Disconnect(RuntimeError):
                pass

            before_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            with self.assertRaises(_Disconnect):
                with store.transaction() as db:
                    seg = next(s for s in store._all_by_meeting(db, "wb_segment", mids[0]) if s.get("type") == "transcript.final")
                    seg["text"] = "未提交回滚污染正文" * 20
                    store._put(db, "wb_segment", f"{mids[0]}:{seg['id']}", seg)
                    raise _Disconnect()
            after_rb = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            self.assertEqual(after_rb, before_chars)

            # (c) Slow LLM / worker latency: runtime dispatches back-to-back learning jobs without waiting 1s throttle
            rt = WorkbenchRuntime(wb)
            dummy_model = object.__new__(TextModel)
            dummy_model.config = wb.provider_settings.current.model
            dummy_model.close = lambda: None
            rt.model = dummy_model
            rt._recipient_for = lambda _svc, **_kw: rec_id
            job_times = []
            second_done = threading.Event()
            remaining = [2]

            def slow_claim(_actor, _rec):
                if remaining[0] > 0:
                    remaining[0] -= 1
                    job_times.append(time.perf_counter())
                    return {"meeting_id": mids[remaining[0]], "recipient_id": rec_id, "before": [], "segments": [], "after": []}
                return None

            def slow_learn(_actor, _work, _svc):
                time.sleep(0.12)  # Simulated slow upstream LLM latency
                if len(job_times) >= 2:
                    second_done.set()
                return True

            bm.claim = slow_claim
            rt._learn = slow_learn
            rt.start()
            try:
                rt.notify(scopes=("learning",))
                self.assertTrue(second_done.wait(timeout=1.5), "back-to-back slow learning jobs stalled on throttle")
                # Gap between job 1 and job 2 must be ~0.12s (LLM latency), NOT >= 1.0s throttle!
                self.assertLess(job_times[1] - job_times[0], 0.6)
            finally:
                rt.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
