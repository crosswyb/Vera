"""Deterministic Phase D tests for V3.1 v11 runtime learning & in-meeting reminder pipeline.

Covers:
- V11 post-meeting runtime (`_tick_learning` & `_learn_v11`): <= 2 KiB catalog, fixed-slot
  `V11LearningEnvelope`, entry-level + relation-level isolation (M41/M42), `OutcomeUnknown`
  anti-resend & worker crash fencing (M50), minutes decoupling (M49), `VERA_MEMORY_EVOLUTION_V2=0`
  kill-switch fallback to v10 (M23).
- V3.1 §7.2 & §10.4 realtime conflict reminder pipeline: coarse screening p95 <= 15ms,
  2-second self-correction zero-flash & zero-model-call (M11), 2.5-3.5s stability wait with
  3.5s hard cap under continuous incomplete turns (M46), local direct judgment zero cloud calls
  in `local_only` mode (M31), pre-display re-verification & T0-T7 budget drop/miss accounting
  (M12/M46), post-display revocation retraction (M34), meeting switch / sequence gap / pagination /
  out-of-order retraction stream reconciliation (M52), and 0 idle SQLite write locks/min (M24).

Zero `time.sleep` calls; 100% synthetic data; loopback HTTP stub uses `tests/loopback_http.py`.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from live.business_memory import LearningPaused
from live.failure_diagnostics import RequestOutcomeUnknown
from live.meeting_ask import MeetingAsk
from live.memory_evolution import (
    COARSE_SCREEN_BUDGET_MS,
    InMeetingReminderCoordinator,
    ReminderStreamState,
    empirical_p95,
    reconcile_reminder_stream_events,
)
from live.model_budget import ModelBudget
from live.provider_settings import ModelService, ProviderSettings
from live.store import LiveError, LiveStore
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.loopback_http import LoopbackThreadingHTTPServer
from tests.test_workbench_ask_session import CaptureModel


class FakeMonotonicClock:
    """Deterministic controllable monotonic clock (zero `time.sleep`!)."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class StubPhaseCMemory:
    """Contract-exact stub implementing locked Phase C/D `BusinessMemory` methods for isolated runtime verification."""

    def __init__(self) -> None:
        self.fact_jobs: list[dict] = []
        self.v10_jobs: list[dict] = []
        self.checked_calls: list[tuple[str, bool]] = []
        self.finished_fact_jobs: list[dict] = []
        self.screen_response: dict | None = None
        self.published_reminders: list[dict] = []
        self.retracted_reminders: list[tuple[str, str, str]] = []
        self.reject_publish_reason: str | None = None
        self.fail_check_on_dispatch: bool = False

    def recover(self, db=None) -> None:
        del db
        return None

    def claim_fact_job(self, actor: dict, recipient: str) -> dict | None:
        if not self.fact_jobs:
            return None
        job = self.fact_jobs.pop(0)
        return {**job, "recipient_id": recipient, "project_id": actor["project_id"]}

    def check_fact_work(
        self,
        actor: dict,
        work: dict,
        recipient_id: str,
        *,
        dispatch: bool = False,
        request_timeout: float | None = None,
    ) -> None:
        del actor, request_timeout
        if self.fail_check_on_dispatch and dispatch:
            raise LiveError("本场已切到仅本机，停止外部发送", 409)
        if not recipient_id or recipient_id != work.get("recipient_id"):
            raise LiveError("接收方已变更", 409)
        self.checked_calls.append((work["meeting_id"], bool(dispatch)))

    def finish_fact_job(
        self,
        actor: dict,
        meeting_id: str,
        lease: str,
        recipient_id: str,
        *,
        parsed_facts: list[dict] | None = None,
        catalog_ref_map: dict | None = None,
        error: str | None = None,
        issues: tuple | list = (),
    ) -> dict:
        record = {
            "actor_id": actor["id"],
            "meeting_id": meeting_id,
            "lease": lease,
            "recipient_id": recipient_id,
            "parsed_facts": parsed_facts,
            "catalog_ref_map": catalog_ref_map,
            "error": error,
            "issues": list(issues),
        }
        self.finished_fact_jobs.append(record)
        return {"status": "failed" if error else "done", "published": len(parsed_facts or ())}

    def claim(self, actor: dict, recipient: str) -> dict | None:
        del actor, recipient
        return self.v10_jobs.pop(0) if self.v10_jobs else None

    def check_work(self, *_args, **_kwargs) -> None:
        return None

    def finish(self, *_args, **_kwargs) -> bool:
        return True

    def screen_in_meeting_candidates(
        self,
        actor: dict,
        meeting_id: str,
        recent_segments: list[dict],
        recipient_id: str,
    ) -> dict | None:
        del actor, meeting_id, recent_segments, recipient_id
        return self.screen_response

    def publish_in_meeting_reminder(self, actor: dict, meeting_id: str, reminder_payload: dict) -> dict:
        del actor
        if self.reject_publish_reason:
            return {"published": False, "status": "rejected", "reason": self.reject_publish_reason}
        self.published_reminders.append({"meeting_id": meeting_id, **reminder_payload})
        return {"published": True, "status": "published", "reminder_id": reminder_payload["reminder_id"]}

    def retract_in_meeting_reminder(self, actor: dict, meeting_id: str, reminder_id_or_key: str, *, reason: str) -> dict:
        del actor
        self.retracted_reminders.append((meeting_id, str(reminder_id_or_key), reason))
        self.published_reminders = [
            r for r in self.published_reminders
            if not (r["meeting_id"] == meeting_id and r["reminder_id"] == reminder_id_or_key)
        ]
        return {"retracted": True}


class MemoryV31RealtimeRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vera-v31-rt-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        self.http_server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        self.http_server.calls = []
        self.model_responder = lambda prompt: {"entries": []}
        self.http_server.on_call = lambda prompt: self.model_responder(prompt)
        server_thread = threading.Thread(
            target=self.http_server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        server_thread.start()
        self.addCleanup(self.http_server.server_close)
        self.addCleanup(self.http_server.shutdown)

        self.endpoint = f"http://127.0.0.1:{self.http_server.server_port}"
        self.env_patch = patch.dict(
            "os.environ",
            {
                "ZSJH_LIVE_MODEL_ENDPOINT": self.endpoint,
                "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                "ZSJH_LIVE_MODEL_NAME": "fixture-model",
                "ZSJH_LIVE_MODEL_API_KEY": "fixture-key",
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "VERA_MEMORY_EVOLUTION_V2": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.store = LiveStore(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        seed = self.store.seed(fixture=True)
        self.owner = self.store.authenticate(seed["members"][0]["token"])
        self.wb = Workbench(self.store, self.root / "meetings", capabilities={"model_enabled": True})
        self.wb.provider_settings = ProviderSettings(self.root / "providers.json")
        self.wb.meeting_ask = MeetingAsk(self.wb, self.wb.provider_settings)
        self.recipient_id = self.wb.meeting_ask.current_recipient()["recipient_id"]

        model_cfg = self.wb.provider_settings.current.model
        self.text_model = TextModel(ModelBudget(limit="unlimited"), model_cfg)
        self.addCleanup(self.text_model.close)

    def _make_runtime_with_stub(self, clock: FakeMonotonicClock | None = None) -> tuple[WorkbenchRuntime, StubPhaseCMemory, dict]:
        clk = clock or FakeMonotonicClock()
        stub = StubPhaseCMemory()
        self.wb.business_memory = stub  # type: ignore[assignment]
        rt = WorkbenchRuntime(self.wb, model=self.text_model, clock=clk)
        self.addCleanup(rt.close)
        actor = rt.principals()[0]
        return rt, stub, actor

    def test_v11_tick_learning_and_learn_v11_with_2kib_catalog_and_two_layer_isolation(self) -> None:
        rt, stub, actor = self._make_runtime_with_stub()

        catalog = [
            {
                "ref": "c1",
                "subject": "星桥生产服务器",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "两台",
                "unit": "台",
                "qualifiers": [{"role": "reconsideration", "text": "压测不过再议"}],
            }
        ]
        catalog_ref_map = {
            "c1": {
                "target_version_id": "e2-v1",
                "issue_id": "star-prod-capacity",
                "initiative_id": "star",
                "subject": "星桥生产服务器",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "两台",
                "numeric_value": 2,
                "unit": "台",
                "auth_epoch": 3,
            }
        }
        stub.fact_jobs.append({
            "meeting_id": "m-star-5",
            "meeting_date": "2026-11-25",
            "lease": "lease-v11-1",
            "phase": "direct_extract",
            "auth_epoch": 3,
            "initiative_id": "star",
            "occurred_at": "2026-11-25T14:30:00+08:00",
            "time_trusted": True,
            "before": [],
            "after": [],
            "segments": [
                {"segment_id": "s1", "text": "因为上次压测没过，星桥生产服务器最终改为三台，保留扩容位。", "revision": 1, "event_seq": 1},
                {"segment_id": "s2", "text": "星桥测试环境服务器维持一台。", "revision": 1, "event_seq": 2},
                {"segment_id": "s3", "text": "大家确认一下今天没有别的议题。", "revision": 1, "event_seq": 3},
            ],
            "catalog": catalog,
            "catalog_ref_map": catalog_ref_map,
        })

        captured_prompts: list[dict] = []

        def responder(prompt: dict) -> dict:
            captured_prompts.append(prompt)
            return {
                "entries": [
                    # 1. Valid replacement with drifting key `server_count` -> normalized to `equipment_quantity`, `c1` -> `e2-v1`
                    {
                        "kind": "decision",
                        "modality": "confirmed",
                        "subject": "星桥生产服务器",
                        "scope": "生产环境",
                        "aspect_key": "server_count",
                        "value": "三台",
                        "numeric_value": 3,
                        "unit": "台",
                        "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                        "changes": [{"relation": "replace", "target": "c1", "aspect_key": "server_count"}],
                        "reason": "上次压测未过",
                        "evidence_ids": [1],
                    },
                    # 2. Valid fact with unknown target `c999` -> relation-level isolation strips bad relation, keeps fact!
                    {
                        "kind": "decision",
                        "modality": "confirmed",
                        "subject": "星桥测试服务器",
                        "scope": "testing",
                        "aspect_key": "台数",
                        "value": "一台",
                        "numeric_value": 1,
                        "unit": "台",
                        "changes": [{"relation": "replace", "target": "c999", "aspect_key": "台数"}],
                        "evidence_ids": [2],
                    },
                    # 3. Hallucinated catalog value ("两台") cited against s3 -> entry-level isolation rejects ONLY this entry!
                    {
                        "kind": "decision",
                        "modality": "confirmed",
                        "subject": "星桥生产服务器",
                        "scope": "production",
                        "aspect_key": "equipment_quantity",
                        "value": "两台",
                        "numeric_value": 2,
                        "unit": "台",
                        "evidence_ids": [3],
                    },
                ]
            }

        self.model_responder = responder
        self.assertTrue(rt._tick_learning())
        self.assertIsNotNone(rt.learning_job)
        assert rt.learning_job is not None
        self.assertTrue(rt.learning_job.result(timeout=5))

        # Verify catalog sent <= 2 KiB and zero internal stable IDs leaked on the wire
        self.assertEqual(len(captured_prompts), 1)
        wire_cat_bytes = len(json.dumps({"catalog": captured_prompts[0]["catalog"]}, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(wire_cat_bytes, 2048)
        self.assertNotIn("e2-v1", json.dumps(captured_prompts[0], ensure_ascii=False))
        self.assertNotIn("star-prod-capacity", json.dumps(captured_prompts[0], ensure_ascii=False))

        # Verify pre-request and pre-dispatch checks both executed
        self.assertEqual(stub.checked_calls, [("m-star-5", False), ("m-star-5", True)])
        self.assertEqual(len(stub.finished_fact_jobs), 1)
        fin = stub.finished_fact_jobs[0]
        self.assertIsNone(fin["error"])
        parsed = fin["parsed_facts"]
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["aspect_key"], "equipment_quantity")
        self.assertEqual(parsed[0]["changes"], [{"relation": "replace", "target": "e2-v1", "aspect_key": "equipment_quantity"}])
        self.assertEqual(parsed[1]["aspect_key"], "equipment_quantity")
        self.assertEqual(parsed[1]["changes"], [])
        self.assertEqual(actor["project_id"], parsed[0]["project_id"])

    def test_m50_outcome_unknown_never_auto_resends_and_worker_crash_fenced(self) -> None:
        rt, stub, actor = self._make_runtime_with_stub()
        work = {
            "meeting_id": "m-unknown",
            "meeting_date": "2026-11-26",
            "lease": "lease-unk-1",
            "phase": "direct_extract",
            "recipient_id": self.recipient_id,
            "project_id": actor["project_id"],
            "segments": [{"segment_id": "s1", "text": "星桥生产环境最终定为三台。", "revision": 1, "event_seq": 1}],
            "before": [],
            "after": [],
            "catalog": None,
            "catalog_ref_map": {},
        }

        call_count = 0

        def raise_unknown(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            raise RequestOutcomeUnknown({"service": "model", "code": "connection_lost_after_send"})

        with patch.object(self.text_model, "_structured", side_effect=raise_unknown):
            ok = rt._learn_v11(actor, work, self.text_model)
        self.assertFalse(ok)
        self.assertEqual(call_count, 1)
        self.assertEqual(len(stub.finished_fact_jobs), 1)
        self.assertEqual(stub.finished_fact_jobs[0]["error"], "outcome_unknown")
        self.assertIsNone(stub.finished_fact_jobs[0]["parsed_facts"])

        # Unhandled persistence crash in background worker MUST fence as `outcome_unknown` in `_reap_workers`
        stub.finished_fact_jobs.clear()
        stub.fact_jobs.append(work)
        with patch.object(rt, "_learn_v11", side_effect=RuntimeError("simulated post-dispatch crash")):
            self.assertTrue(rt._tick_learning())
            assert rt.learning_job is not None
            with self.assertRaises(RuntimeError):
                rt.learning_job.result(timeout=5)
            rt._reap_workers()
        self.assertEqual(len(stub.finished_fact_jobs), 1)
        self.assertEqual(stub.finished_fact_jobs[0]["error"], "outcome_unknown")

    def test_m49_and_m23_minutes_decoupling_and_kill_switch_fallback(self) -> None:
        rt, stub, _actor = self._make_runtime_with_stub()

        # M49: Summary failure or absence never blocks v11 fact extraction, and LearningPaused returns False cleanly
        stub.fact_jobs.append({
            "meeting_id": "m-decoupled",
            "meeting_date": "2026-11-28",
            "lease": "lease-dec-1",
            "phase": "direct_extract",
            "segments": [{"segment_id": "s1", "text": "青杉样机验收须连续运行七十二小时。", "revision": 1, "event_seq": 1}],
            "catalog": None,
            "catalog_ref_map": {},
        })
        self.model_responder = lambda _p: {
            "entries": [
                {
                    "kind": "rule",
                    "modality": "confirmed",
                    "subject": "青杉样机",
                    "aspect_key": "acceptance_rule",
                    "value": "连续运行七十二小时",
                    "evidence_ids": [1],
                }
            ]
        }
        with patch.object(self.wb, "summary_work", return_value=None):
            self.assertTrue(rt._tick_learning())
            assert rt.learning_job is not None
            self.assertTrue(rt.learning_job.result(timeout=5))
        self.assertEqual(len(stub.finished_fact_jobs), 1)
        self.assertEqual(len(stub.finished_fact_jobs[0]["parsed_facts"]), 1)

        # M23: VERA_MEMORY_EVOLUTION_V2=0 skips v11 `claim_fact_job` and falls back to legacy v10 `claim`
        stub.fact_jobs.append({"meeting_id": "m-should-not-claim", "lease": "l2", "segments": []})
        v10_claimed: list[str] = []
        stub.v10_jobs.append({"meeting_id": "m-v10-legacy", "recipient_id": self.recipient_id, "before": [], "segments": [], "after": []})
        with patch.dict("os.environ", {"VERA_MEMORY_EVOLUTION_V2": "0"}):
            with patch.object(rt, "_learn", side_effect=lambda _a, w, _s: (v10_claimed.append(w["meeting_id"]), True)[1]):
                rt.next_learning_check = 0
                self.assertTrue(rt._tick_learning())
                assert rt.learning_job is not None
                self.assertTrue(rt.learning_job.result(timeout=5))
        self.assertEqual(v10_claimed, ["m-v10-legacy"])
        # v11 job remained untouched in queue!
        self.assertEqual(len(stub.fact_jobs), 1)

    def test_m11_two_second_self_correction_zero_flash_and_zero_model_call(self) -> None:
        clk = FakeMonotonicClock(500.0)
        coord = InMeetingReminderCoordinator(clock=clk)
        published: list[dict] = []
        retracted: list[tuple[str, str]] = []
        model_calls = 0

        screen_star_prod = {
            "authorized_local": True,
            "authorized_model": True,
            "auth_epoch": 2,
            "initiative_id": "star",
            "candidates": [
                {
                    "issue_id": "star-prod-capacity",
                    "aspect_key": "equipment_quantity",
                    "scope": "production",
                    "active_version": "e5-v1",
                    "alert_kind": "decision_diff",
                    "resolved_state": {
                        "status": "active",
                        "current_value": "三台",
                        "current_numeric_value": 3,
                        "current_unit": "台",
                        "allow_proactive_use": True,
                        "qualifiers": [{"text": "保留扩容位"}],
                    },
                    "minimal_facts": [{"value": "三台"}],
                    "source_refs": [{"meeting_id": "m5", "segment_id": "s18"}],
                }
            ],
        }

        def refine_spy(_cand):
            nonlocal model_calls
            model_calls += 1
            return {"should_remind": True}

        # t = 500.0s: Speaker says "生产按两台排吧"
        coord.ingest_screened_turn(
            "m-live-7",
            [{"segment_id": "s1", "text": "生产按两台排吧。", "revision": 1, "event_seq": 1, "t0_monotonic": 499.8, "t1_monotonic": 500.0}],
            screen_star_prod,
            screen_elapsed_ms=2.4,
        )
        self.assertTrue(coord.has_pending("m-live-7"))

        # t = 501.4s (1.4s later, within 2-second self-correction window): drain must NOT publish or call model!
        clk.advance(1.4)
        coord.drain_due(
            publish_fn=lambda mid, p: (published.append(p), True)[1],
            refine_fn=refine_spy,
            retract_fn=lambda rid, rsn: retracted.append((rid, rsn)),
        )
        self.assertEqual(published, [])
        self.assertEqual(model_calls, 0)

        # t = 501.6s (1.6s after utterance): Speaker clarifies "我说的是测试环境"
        clk.advance(0.2)
        coord.ingest_screened_turn(
            "m-live-7",
            [{"segment_id": "s2", "text": "我说的是测试环境。", "revision": 1, "event_seq": 2, "t0_monotonic": 501.5, "t1_monotonic": 501.6}],
            {"authorized_local": True, "authorized_model": True, "auth_epoch": 2, "initiative_id": "star", "candidates": []},
            screen_elapsed_ms=1.8,
        )
        self.assertFalse(coord.has_pending("m-live-7"))

        # Advance 10 more seconds: ZERO flash, ZERO retraction needed, ZERO model calls!
        clk.advance(10.0)
        coord.drain_due(
            publish_fn=lambda mid, p: (published.append(p), True)[1],
            refine_fn=refine_spy,
            retract_fn=lambda rid, rsn: retracted.append((rid, rsn)),
        )
        tel = coord.telemetry_snapshot()
        self.assertEqual(published, [])
        self.assertEqual(retracted, [])
        self.assertEqual(model_calls, 0)
        self.assertEqual(tel["displayed_count"], 0)
        self.assertEqual(tel["flash_retracted_within_5s_count"], 0)
        self.assertEqual(tel["self_corrected_zero_flash_count"], 1)
        self.assertLessEqual(tel["coarse_screen_p95_ms"], COARSE_SCREEN_BUDGET_MS)

    def test_m12_conflict_visible_within_6s_deduplication_and_ignore_scope(self) -> None:
        clk = FakeMonotonicClock(1000.0)
        rt, stub, actor = self._make_runtime_with_stub(clock=clk)
        coord = rt.reminder_coordinator

        screen_star_prod = {
            "authorized_local": True,
            "authorized_model": True,
            "auth_epoch": 4,
            "initiative_id": "star",
            "candidates": [
                {
                    "issue_id": "star-prod-capacity",
                    "aspect_key": "equipment_quantity",
                    "scope": "production",
                    "active_version": "e5-v1",
                    "alert_kind": "decision_diff",
                    "resolved_state": {
                        "status": "active",
                        "current_value": "三台",
                        "current_numeric_value": 3,
                        "current_unit": "台",
                        "allow_proactive_use": True,
                        "qualifiers": [{"text": "保留扩容位"}],
                    },
                    "source_refs": [{"meeting_id": "m5", "segment_id": "s18"}],
                }
            ],
        }

        # T0 = 999.5s, T1 = 1000.0s
        coord.ingest_screened_turn(
            "m-live-7",
            [{"segment_id": "s10", "text": "生产环境还是按两台排期吧。", "revision": 1, "event_seq": 10, "t0_monotonic": 999.5, "t1_monotonic": 1000.0}],
            screen_star_prod,
            screen_elapsed_ms=3.1,
        )

        # Advance 2.6s -> T6 = 1002.6s (`T6 - T0 = 3.1s <= 6.0s`, `T6 - T1 = 2.6s <= 5.0s`)
        clk.advance(2.6)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(len(stub.published_reminders), 1)
        card = stub.published_reminders[0]
        self.assertEqual(card["issue_id"], "star-prod-capacity")
        self.assertIn("三台", card["summary"])
        self.assertEqual(card["source_refs"], [{"meeting_id": "m5", "segment_id": "s18"}])

        # Duplicate mention of the same conflict in the same meeting MUST NOT publish again
        clk.advance(1.0)
        coord.ingest_screened_turn(
            "m-live-7",
            [{"segment_id": "s11", "text": "对，生产先按两台排。", "revision": 1, "event_seq": 11, "t0_monotonic": 1003.4, "t1_monotonic": 1003.6}],
            screen_star_prod,
            screen_elapsed_ms=2.0,
        )
        clk.advance(4.0)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(len(stub.published_reminders), 1)

        # User clicks "忽略" -> immediately retracts card and suppresses same change in m-live-7,
        # while a DIFFERENT meeting `m-live-8` is NOT suppressed!
        rt.ignore_meeting_reminder(
            actor,
            "m-live-7",
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            active_version="e5-v1",
        )
        self.assertEqual(stub.published_reminders, [])
        self.assertEqual(len(stub.retracted_reminders), 1)

        coord.ingest_screened_turn(
            "m-live-7",
            [{"segment_id": "s12", "text": "再说一次生产按两台排期。", "revision": 1, "event_seq": 12}],
            screen_star_prod,
        )
        self.assertFalse(coord.has_pending("m-live-7"))

        coord.ingest_screened_turn(
            "m-live-8",
            [{"segment_id": "s1", "text": "生产按两台排期。", "revision": 1, "event_seq": 1}],
            screen_star_prod,
        )
        self.assertTrue(coord.has_pending("m-live-8"))

    def test_m46_bounded_35s_continuation_cap_late_drop_and_early_topic_switch_honest_miss_accounting(self) -> None:
        clk = FakeMonotonicClock(2000.0)
        coord = InMeetingReminderCoordinator(clock=clk)
        published: list[dict] = []

        screen_cand = {
            "authorized_local": True,
            "authorized_model": True,
            "auth_epoch": 1,
            "initiative_id": "star",
            "candidates": [
                {
                    "issue_id": "star-prod-capacity",
                    "aspect_key": "equipment_quantity",
                    "scope": "production",
                    "active_version": "e5-v1",
                    "alert_kind": "decision_diff",
                    "resolved_state": {
                        "status": "active",
                        "current_value": "三台",
                        "current_numeric_value": 3,
                        "current_unit": "台",
                        "allow_proactive_use": True,
                    },
                }
            ],
        }

        # 1. Incomplete turn cues ("但...", "等一下...", "不过...") arriving repeatedly MUST NOT reset past +3.5s hard cap!
        coord.ingest_screened_turn(
            "m-46-a",
            [{"segment_id": "s1", "text": "生产按两台排期，但", "t0_monotonic": 1999.9, "t1_monotonic": 2000.0}],
            screen_cand,
        )
        for step_idx in range(1, 5):
            clk.advance(0.7)  # 2000.7, 2001.4, 2002.1, 2002.8
            coord.ingest_screened_turn(
                "m-46-a",
                [{"segment_id": f"s{step_idx + 1}", "text": "等一下，容我想想，不过", "t0_monotonic": clk() - 0.1, "t1_monotonic": clk()}],
                screen_cand,
            )
        # Hard cap MUST remain anchored at initial `2000.0 + 3.5 = 2003.5` (never pushed to `2002.8 + 3.5 = 2006.3`!)
        due = coord.next_due_monotonic("m-46-a")
        self.assertEqual(due, 2003.5)
        clk.now = 2003.5
        evs_a = coord.drain_due(publish_fn=lambda _m, p: (published.append(p), True)[1])
        self.assertEqual(evs_a[0].outcome, "published")
        self.assertAlmostEqual(evs_a[0].t6_monotonic - 1999.9, 3.6, places=4)

        # 2. Slow finalization / late arrival (`T6 - T0 > 6.0s`) MUST drop before display and count as missed!
        clk.now = 3000.0
        coord.ingest_screened_turn(
            "m-46-late",
            [{"segment_id": "s1", "text": "生产按两台排期。", "t0_monotonic": 2996.0, "t1_monotonic": 3000.0}],
            screen_cand,
        )
        # At T3 = 3002.5s, T3 - T0 = 6.5s > 6.0s budget -> dropped_late_budget!
        clk.advance(2.6)
        evs_late = coord.drain_due(publish_fn=lambda _m, p: (published.append(p), True)[1])
        self.assertEqual(evs_late[0].outcome, "dropped_late_budget")
        self.assertTrue(evs_late[0].should_have_reminded)
        self.assertEqual(len(published), 1)  # Late card NOT published!

        # 3. Early topic switch at +1.5s (`T7 < T3`) MUST drop without firing and count in `dropped_topic_switched_count`!
        clk.now = 4000.0
        coord.ingest_screened_turn(
            "m-46-switch",
            [{"segment_id": "s1", "text": "生产按两台排期。", "t0_monotonic": 3999.8, "t1_monotonic": 4000.0}],
            screen_cand,
        )
        clk.advance(1.5)
        coord.ingest_screened_turn(
            "m-46-switch",
            [{"segment_id": "s2", "text": "换个话题，接下来看蓝鲸项目验收。", "t0_monotonic": 4001.4, "t1_monotonic": 4001.5}],
            {"authorized_local": True, "authorized_model": True, "auth_epoch": 1, "initiative_id": "whale", "candidates": []},
        )
        evs_sw = coord.drain_due(publish_fn=lambda _m, p: (published.append(p), True)[1])
        self.assertEqual(evs_sw[0].outcome, "dropped_topic_switched")
        self.assertTrue(evs_sw[0].should_have_reminded)

        tel = coord.telemetry_snapshot()
        # 3 total `should_remind` events: only 1 arrived within 6s, 1 dropped late, 1 dropped topic-switched -> ratio = 1/3!
        self.assertEqual(tel["total_should_remind_events"], 3)
        self.assertEqual(tel["displayed_count"], 1)
        self.assertEqual(tel["dropped_late_count"], 1)
        self.assertEqual(tel["dropped_topic_switched_count"], 1)
        self.assertAlmostEqual(tel["arrived_within_6s_ratio"], round(1 / 3, 6))

        # Verify empirical_p95 never sums stage percentiles
        paired_totals = [a + b for a, b in [(0.5, 4.0), (4.0, 0.5), (1.0, 2.0), (1.5, 1.5)]]
        # Each sum <= 4.5s, whereas p95([0.5,4.0,1.0,1.5]) + p95([4.0,0.5,2.0,1.5]) would falsely yield 8.0s!
        self.assertEqual(empirical_p95(paired_totals), 4.5)

    def test_m31_and_m34_local_only_zero_cloud_calls_and_revocation_retraction(self) -> None:
        clk = FakeMonotonicClock(5000.0)
        rt, stub, actor = self._make_runtime_with_stub(clock=clk)
        coord = rt.reminder_coordinator
        http_calls_before = len(self.http_server.calls)

        # M31a: `local_only=True` WITH `authorized_local=True` -> local direct conflict settles with ZERO HTTP calls!
        local_direct_screen = {
            "authorized_local": True,
            "authorized_model": False,
            "auth_epoch": 7,
            "initiative_id": "star",
            "candidates": [
                {
                    "issue_id": "star-prod-capacity",
                    "aspect_key": "equipment_quantity",
                    "scope": "production",
                    "active_version": "e5-v1",
                    "alert_kind": "decision_diff",
                    "resolved_state": {
                        "status": "active",
                        "current_value": "三台",
                        "current_numeric_value": 3,
                        "current_unit": "台",
                        "allow_proactive_use": True,
                    },
                }
            ],
        }
        coord.ingest_screened_turn(
            "m-local-only",
            [{"segment_id": "s1", "text": "生产按两台排期。", "t0_monotonic": 4999.8, "t1_monotonic": 5000.0}],
            local_direct_screen,
            local_only=True,
        )
        clk.advance(3.0)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(len(stub.published_reminders), 1)
        self.assertFalse(stub.published_reminders[0]["model_used"])
        self.assertEqual(len(self.http_server.calls), http_calls_before)

        # M34: Revoking permission after display immediately retracts active reminder!
        rt.retract_meeting_reminders(actor, "m-local-only", reason="permission_revoked")
        self.assertEqual(stub.published_reminders, [])
        self.assertEqual(stub.retracted_reminders[-1][2], "permission_revoked")

        # M31b: Candidate requiring model refinement in `local_only=True` stays silent with ZERO cloud calls!
        ambiguous_screen = {
            "authorized_local": True,
            "authorized_model": True,
            "auth_epoch": 8,
            "initiative_id": "star",
            "candidates": [
                {
                    "issue_id": "star-policy",
                    "aspect_key": "review_policy",
                    "scope": "production",
                    "active_version": "pol-v1",
                    "alert_kind": "decision_diff",
                    "require_model_refinement": True,
                    "resolved_state": {
                        "status": "active",
                        "current_value": "人工三级审批",
                        "allow_proactive_use": True,
                    },
                }
            ],
        }
        coord.ingest_screened_turn(
            "m-local-only-2",
            [{"segment_id": "s2", "text": "这批单子直接走快速通道放行。", "t0_monotonic": 5010.0, "t1_monotonic": 5010.2}],
            ambiguous_screen,
            local_only=True,
        )
        clk.advance(12.0)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(stub.published_reminders, [])
        self.assertEqual(len(self.http_server.calls), http_calls_before)

    def test_m52_rapid_meeting_switch_sequence_gap_pagination_and_out_of_order_retraction(self) -> None:
        state = ReminderStreamState(active_meeting_id="m-old", auth_epoch=2)
        state = reconcile_reminder_stream_events(
            state,
            [{"kind": "reminder.published", "meeting_id": "m-old", "auth_epoch": 2, "event_seq": 1, "reminder_id": "r-old", "revision": 1}],
        )
        self.assertIn("r-old", state.visible_cards)

        # 1. Switch to `m-new`, while a late `m-old` publish arrives -> `m-new` shows ZERO old-meeting cards!
        state = reconcile_reminder_stream_events(
            state,
            [{"kind": "reminder.published", "meeting_id": "m-old", "auth_epoch": 2, "event_seq": 2, "reminder_id": "r-old-late", "revision": 1}],
            switch_to_meeting_id="m-new",
        )
        self.assertEqual(state.active_meeting_id, "m-new")
        self.assertEqual(state.visible_cards, {})

        # 2. Out-of-order delivery: `reminder.retracted(rev=2)` arrives BEFORE `reminder.published(rev=1)`!
        state = reconcile_reminder_stream_events(
            state,
            [
                {"kind": "reminder.retracted", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 1, "reminder_id": "r-ooo", "revision": 2},
                {"kind": "reminder.published", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 2, "reminder_id": "r-ooo", "revision": 1},
            ],
        )
        self.assertEqual(state.visible_cards, {})

        # 3. Normal publish at seq=3, then manual pagination (`manual_page_offset=50`) + event gap (`seq=7` without 4..6)!
        state = reconcile_reminder_stream_events(
            state,
            [{"kind": "reminder.published", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 3, "reminder_id": "r-live", "revision": 1}],
        )
        self.assertIn("r-live", state.visible_cards)

        state = reconcile_reminder_stream_events(
            state,
            [{"kind": "reminder.published", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 7, "reminder_id": "r-after-gap", "revision": 1}],
            manual_page_offset=50,
        )
        # Gap detected: unverified cached cards cleared until missed events 4..6 are backfilled; pagination didn't skip cursor!
        self.assertTrue(state.gap_detected)
        self.assertEqual(state.needs_backfill_from_seq, 3)
        self.assertEqual(state.transcript_page_offset, 50)
        self.assertEqual(state.visible_cards, {})

        # Backfill delivers seq 4..7 (containing retraction of r-live at seq=5 and valid r-after-gap at seq=7)
        state = reconcile_reminder_stream_events(
            state,
            [
                {"kind": "reminder.retracted", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 5, "reminder_id": "r-live", "revision": 2},
                {"kind": "reminder.published", "meeting_id": "m-new", "auth_epoch": 2, "event_seq": 7, "reminder_id": "r-after-gap", "revision": 1},
            ],
            backfill_complete=True,
        )
        self.assertFalse(state.gap_detected)
        self.assertEqual(set(state.visible_cards), {"r-after-gap"})

    def test_m24_idle_runtime_zero_sqlite_write_locks_per_minute(self) -> None:
        # Create an active meeting with 1 segment, run initial watermark pass, then verify 60 seconds of idle ticks
        # acquire ZERO SQLite `store.transaction()` write locks!
        with tempfile.TemporaryDirectory(prefix="vera-m24-idle-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "idle.sqlite3")) as store:
                seed = store.seed(fixture=True)
                owner = store.authenticate(seed["members"][0]["token"])
                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True, "debounce_seconds": 0})
                wb.provider_settings = ProviderSettings(root / "providers.json")
                wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
                _ = wb.meeting_ask.current_recipient()

                mid = wb.create(owner, NewMeeting(title="星桥例行周会", data_scope="synthetic"))["id"]
                wb.utterance(owner, mid, Utterance(segment_id="s1", text="大家先签到。"))
                with store.transaction() as db:
                    m_doc = store._get(db, "wb_meeting", mid)
                    m_doc["coordinator_state"] = "idle"
                    m_doc["coordinator_cursor"] = m_doc["seq"]
                    wb._save(db, m_doc)

                clk = FakeMonotonicClock(10000.0)
                with closing(WorkbenchRuntime(wb, model=self.text_model, clock=clk)) as rt:
                    rt.step_in_meeting_reminders()

                    # Now enforce ZERO write transactions across 60 ticks spanning 60 simulated seconds!
                    with patch.object(store, "transaction", side_effect=AssertionError("unexpected idle SQLite write lock")):
                        for _ in range(60):
                            clk.advance(1.0)
                            rt.next_learning_check = 0
                            rt.next_reading_check = clk() + 100.0
                            rt.next_audio_check = clk() + 100.0
                            rt.tick()

    def test_step3_single_pass_model_refinement_t4_t5_and_no_fallback_on_timeout(self) -> None:
        clk = FakeMonotonicClock(8000.0)
        rt, stub, actor = self._make_runtime_with_stub(clock=clk)
        coord = rt.reminder_coordinator

        refinement_prompts: list[dict] = []

        def make_ambiguous_screen(issue_suffix: str) -> dict:
            return {
                "authorized_local": True,
                "authorized_model": True,
                "auth_epoch": 9,
                "initiative_id": "star",
                "candidates": [
                    {
                        "issue_id": f"star-policy-{issue_suffix}",
                        "aspect_key": "review_policy",
                        "scope": "production",
                        "active_version": f"pol-{issue_suffix}",
                        "alert_kind": "decision_diff",
                        "require_model_refinement": True,
                        "resolved_state": {
                            "status": "active",
                            "current_value": "人工三级审批",
                            "allow_proactive_use": True,
                        },
                        "minimal_facts": [
                            {"aspect_key": "review_policy", "scope": "production", "value": "人工三级审批"},
                        ],
                    }
                ],
            }

        # Case 1: Actionable conflict confirmed by single-pass model refinement (T4..T5 recorded, <=3 minimal facts sent)
        def responder_actionable(prompt: dict) -> dict:
            refinement_prompts.append(prompt)
            clk.advance(0.4)  # Simulate 400ms model latency between T4 and T5
            return {
                "should_remind": True,
                "alert_kind": "decision_diff",
                "disposition": "actionable_conflict",
                "headline": "审批流程与现行定案不同",
                "summary": "现行要求人工三级审批，当前正准备跳过审批直接放行。",
                "doubt_or_question": "本次是否调整审批口径？",
                "cited_segment_ids": [1],
            }

        self.model_responder = responder_actionable
        coord.ingest_screened_turn(
            "m-refine-1",
            [{"segment_id": "s1", "text": "这批生产订单明天直接走免审通道放行。", "t0_monotonic": 7999.8, "t1_monotonic": 8000.0}],
            make_ambiguous_screen("1"),
        )
        clk.advance(3.0)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(len(refinement_prompts), 1)
        self.assertLessEqual(len(refinement_prompts[0]["approved_project_facts"]), 3)
        self.assertEqual(len(stub.published_reminders), 1)
        self.assertTrue(stub.published_reminders[0]["model_used"])
        self.assertEqual(stub.published_reminders[0]["headline"], "审批流程与现行定案不同")

        ev = coord.telemetry_snapshot()["events"][-1]
        self.assertEqual(ev.outcome, "published")
        self.assertIsNotNone(ev.t4_monotonic)
        self.assertIsNotNone(ev.t5_monotonic)
        assert ev.t3_monotonic is not None and ev.t4_monotonic is not None and ev.t5_monotonic is not None and ev.t6_monotonic is not None
        self.assertLessEqual(ev.t0_monotonic, ev.t1_monotonic)
        self.assertLessEqual(ev.t1_monotonic, ev.t3_monotonic)
        self.assertLessEqual(ev.t3_monotonic, ev.t4_monotonic)
        self.assertLess(ev.t4_monotonic, ev.t5_monotonic)
        self.assertLessEqual(ev.t5_monotonic, ev.t6_monotonic)

        # Case 2: Model classifies as `quoting_history` -> stays silent!
        stub.published_reminders.clear()
        self.model_responder = lambda _p: {
            "should_remind": False,
            "alert_kind": "decision_diff",
            "disposition": "quoting_history",
            "headline": "",
            "summary": "",
            "doubt_or_question": "",
            "cited_segment_ids": [],
        }
        coord.ingest_screened_turn(
            "m-refine-2",
            [{"segment_id": "s2", "text": "我记得以前讨论过免审通道。", "t0_monotonic": clk() - 0.1, "t1_monotonic": clk()}],
            make_ambiguous_screen("2"),
        )
        clk.advance(3.2)
        rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(stub.published_reminders, [])
        self.assertEqual(coord.telemetry_snapshot()["events"][-1].outcome, "suppressed_by_model")

        # Case 3: Model errors/times out -> stays silent, counts honestly in `dropped_model_error_count`, zero search fallback!
        coord.ingest_screened_turn(
            "m-refine-3",
            [{"segment_id": "s3", "text": "生产这批单子直接走快速通道放行。", "t0_monotonic": clk() - 0.1, "t1_monotonic": clk()}],
            make_ambiguous_screen("3"),
        )
        clk.advance(3.2)
        with patch.object(self.text_model, "adjudicate_in_meeting_reminder", side_effect=TimeoutError("model deadline exceeded")):
            rt.step_in_meeting_reminders(actors=[actor])
        self.assertEqual(stub.published_reminders, [])
        tel = coord.telemetry_snapshot()
        self.assertEqual(tel["dropped_model_error_count"], 1)

    def test_real_business_memory_v11_learning_and_live_reminder_e2e(self) -> None:
        """End-to-end integration against real Phase C `BusinessMemory` (`_tick_learning` -> `wb_memory_fact` -> live reminder -> retract)."""
        with tempfile.TemporaryDirectory(prefix="vera-v31-e2e-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "e2e.sqlite3")) as store:
                seed = store.seed(fixture=True)
                owner = store.authenticate(seed["members"][0]["token"])
                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True, "debounce_seconds": 0})
                wb.provider_settings = ProviderSettings(root / "providers.json")
                wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
                recipient_id = wb.meeting_ask.current_recipient()["recipient_id"]

                # Enable real BusinessMemory with V3.1 cross_meeting_assist=True
                wb.business_memory.configure(
                    owner,
                    recipient_id,
                    True,
                    realtime=True,
                    history=True,
                    learn_future=True,
                    cross_meeting_assist=True,
                )

                # 1. Conduct & end Meeting 1 so `wb_memory_fact_job` is scheduled and extracted into SQLite `wb_memory_fact`
                m1 = wb.create(owner, NewMeeting(title="星桥架构定案会", data_scope="synthetic"))
                mid1 = m1["id"]
                wb.utterance(owner, mid1, Utterance(segment_id="s1", text="星桥生产服务器最终定为三台，保留扩容位。"))
                wb.control(owner, mid1, "end")
                wb.business_memory.schedule_fact_job(owner, mid1, explicit=True)

                self.model_responder = lambda _prompt: {
                    "entries": [
                        {
                            "kind": "decision",
                            "modality": "confirmed",
                            "subject": "星桥生产服务器",
                            "initiative": "星桥",
                            "scope": "production",
                            "aspect_key": "服务器数量",
                            "value": "三台",
                            "numeric_value": 3,
                            "unit": "台",
                            "qualifiers": [
                                {"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]},
                            ],
                            "changes": [{"relation": "add", "target": None, "aspect_key": "equipment_quantity"}],
                            "evidence_ids": [1],
                        }
                    ]
                }

                clk = FakeMonotonicClock(20000.0)
                with closing(WorkbenchRuntime(wb, model=self.text_model, clock=clk)) as rt:
                    actor = rt.principals()[0]
                    dispatched = rt._tick_learning()
                    self.assertTrue(dispatched)
                    assert rt.learning_job is not None
                    self.assertTrue(rt.learning_job.result(timeout=5))

                    with store.read_transaction() as db:
                        fact_rows = [
                            json.loads(raw)
                            for (raw,) in db.execute("SELECT data FROM records WHERE kind='wb_memory_fact'").fetchall()
                        ]
                        fact_jobs = [
                            json.loads(raw)
                            for (raw,) in db.execute("SELECT data FROM records WHERE kind='wb_memory_fact_job'").fetchall()
                        ]
                    self.assertEqual(len(fact_rows), 1)
                    self.assertEqual(fact_rows[0]["aspect_key"], "equipment_quantity")
                    self.assertEqual(fact_rows[0]["numeric_value"], 3)
                    self.assertEqual(fact_jobs[0]["status"], "done")

                    # 2. Open active Meeting 2 and utter a conflicting scheduling push ("两台") -> stability wait -> local direct publish!
                    calls_before_live = len(self.http_server.calls)
                    m2 = wb.create(owner, NewMeeting(title="星桥排期跟进会", data_scope="synthetic"))
                    mid2 = m2["id"]
                    wb.utterance(owner, mid2, Utterance(segment_id="s-live-1", text="星桥生产服务器还是按两台排期推进吧。"))

                    # Step 1+2: Coarse screen + stability window opened (not displayed yet at +1.0s!)
                    self.assertTrue(rt.step_in_meeting_reminders(actors=[actor]))
                    clk.advance(1.0)
                    rt.step_in_meeting_reminders(actors=[actor])
                    with store.read_transaction() as db:
                        early_rems = [
                            json.loads(raw)
                            for (raw,) in db.execute(
                                "SELECT data FROM records WHERE kind='wb_memory_control' AND id LIKE ?",
                                (f"%:reminder:{mid2}:%",),
                            ).fetchall()
                        ]
                    self.assertEqual(early_rems, [])

                    # Advance past stability window (3.0s total) -> local direct judgment publishes reminder with ZERO cloud calls!
                    clk.advance(2.1)
                    self.assertTrue(rt.step_in_meeting_reminders(actors=[actor]))
                    self.assertEqual(len(self.http_server.calls), calls_before_live)

                    with store.read_transaction() as db:
                        active_rems = [
                            json.loads(raw)
                            for (raw,) in db.execute(
                                "SELECT data FROM records WHERE kind='wb_memory_control' AND id LIKE ?",
                                (f"%:reminder:{mid2}:%",),
                            ).fetchall()
                        ]
                        pub_events = [
                            json.loads(raw)
                            for (raw,) in db.execute(
                                "SELECT data FROM events WHERE meeting=? ORDER BY seq",
                                (mid2,),
                            ).fetchall()
                            if json.loads(raw).get("type") == "memory.reminder_published"
                        ]
                    self.assertEqual(len(active_rems), 1)
                    self.assertEqual(active_rems[0]["status"], "active")
                    self.assertEqual(active_rems[0]["aspect_key"], "equipment_quantity")
                    self.assertEqual(len(pub_events), 1)
                    cont = wb.business_memory.meeting_continuity(owner, mid2)
                    self.assertEqual(len(cont["active_reminders"]), 1)

                    # 3. Retract reminder immediately (M34) and verify real SQLite state + `memory.reminder_retracted` event!
                    retracted_ids = rt.retract_meeting_reminders(actor, mid2, reason="source_revoked")
                    self.assertEqual(retracted_ids, [active_rems[0]["id"]])
                    with store.read_transaction() as db:
                        after_rems = [
                            json.loads(raw)
                            for (raw,) in db.execute(
                                "SELECT data FROM records WHERE kind='wb_memory_control' AND id LIKE ?",
                                (f"%:reminder:{mid2}:%",),
                            ).fetchall()
                        ]
                        ret_events = [
                            json.loads(raw)
                            for (raw,) in db.execute(
                                "SELECT data FROM events WHERE meeting=? ORDER BY seq",
                                (mid2,),
                            ).fetchall()
                            if json.loads(raw).get("type") == "memory.reminder_retracted"
                        ]
                    self.assertEqual(after_rems[0]["status"], "retracted")
                    self.assertEqual(len(ret_events), 1)
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid2)["active_reminders"], [])

    def test_stability_window_revoke_local_only_or_end_meeting_makes_zero_cloud_calls(self) -> None:
        """Verifier #39 regression: revoking assist / capability / switching local_only / ending meeting during 2.5-3.5s window sends 0 cloud HTTP requests."""
        with tempfile.TemporaryDirectory(prefix="vera-v31-fence-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "fence.sqlite3")) as store:
                seed = store.seed(fixture=True)
                owner = store.authenticate(seed["members"][0]["token"])
                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True, "debounce_seconds": 0})
                wb.provider_settings = ProviderSettings(root / "providers.json")
                wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
                recipient_id = wb.meeting_ask.current_recipient()["recipient_id"]

                self.model_responder = lambda _prompt: {
                    "should_remind": True,
                    "alert_kind": "decision_diff",
                    "disposition": "actionable_conflict",
                    "headline": "不应触发外发",
                    "summary": "撤权后不应收到此响应",
                    "doubt_or_question": "",
                    "cited_segment_ids": [1],
                }

                def enable_all() -> str:
                    wb.business_memory.configure(
                        owner,
                        recipient_id,
                        True,
                        realtime=True,
                        history=True,
                        learn_future=True,
                        cross_meeting_assist=True,
                        capabilities={"in_meeting_local": True, "in_meeting_model": True, "live_reminder": True},
                    )
                    with store.read_transaction() as db:
                        project = wb.business_memory._owner(db, owner)
                        return str(wb.business_memory._config(db, project).get("epoch") or "")

                def seed_pending_model_candidate(rt: WorkbenchRuntime, clk: FakeMonotonicClock, title: str) -> tuple[str, str]:
                    epoch = enable_all()
                    mid = wb.create(owner, NewMeeting(title=title, data_scope="synthetic"))["id"]
                    wb.utterance(owner, mid, Utterance(segment_id="s-ambig", text="星桥生产订单明天走快速通道放行。"))
                    with store.read_transaction() as db:
                        seg_doc = json.loads(
                            db.execute(
                                "SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<? LIMIT 1",
                                (mid + ":", mid + ";"),
                            ).fetchone()[0]
                        )
                    # Advance watermark on active meeting first
                    rt.step_in_meeting_reminders()
                    rt.reminder_coordinator.ingest_screened_turn(
                        mid,
                        [{"segment_id": seg_doc["segment_id"], "revision": seg_doc["revision"], "text": seg_doc["text"], "t0_monotonic": clk() - 0.1, "t1_monotonic": clk()}],
                        {
                            "authorized_local": True,
                            "authorized_model": True,
                            "auth_epoch": epoch,
                            "initiative_id": "星桥",
                            "candidates": [
                                {
                                    "issue_id": "星桥:review_policy",
                                    "aspect_key": "review_policy",
                                    "scope": "production",
                                    "active_version": 1,
                                    "alert_kind": "candidate_check",
                                    "has_local_diff_signal": False,
                                    "resolved_state": "active",
                                    "minimal_facts": [
                                        {"aspect_key": "review_policy", "scope": "production", "value": "人工三级审批"},
                                    ],
                                }
                            ],
                        },
                    )
                    self.assertTrue(rt.reminder_coordinator.has_pending(mid))
                    return mid, seg_doc["segment_id"]

                clk = FakeMonotonicClock(30000.0)
                with closing(WorkbenchRuntime(wb, model=self.text_model, clock=clk)) as rt:
                    actor = rt.principals()[0]

                    # Subcase A: Revoke `cross_meeting_assist=False` AND end meeting during stability window (exact #39 reproduction)
                    calls_before = len(self.http_server.calls)
                    mid_a, _ = seed_pending_model_candidate(rt, clk, "星桥撤权与结会复现")
                    wb.business_memory.configure(owner, recipient_id, True, realtime=False, cross_meeting_assist=False)
                    wb.control(owner, mid_a, "end")
                    clk.advance(3.5)
                    rt.step_in_meeting_reminders(actors=[actor])
                    self.assertEqual(len(self.http_server.calls), calls_before)
                    self.assertFalse(rt.reminder_coordinator.has_pending(mid_a))
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid_a)["active_reminders"], [])

                    # Subcase B: Meeting stays `active`, but `cross_meeting_assist` (or `in_meeting_model`) turned off during window
                    calls_before = len(self.http_server.calls)
                    mid_b, _ = seed_pending_model_candidate(rt, clk, "星桥活跃会中途关模型精判")
                    wb.business_memory.configure(
                        owner,
                        recipient_id,
                        True,
                        realtime=True,
                        history=True,
                        cross_meeting_assist=True,
                        capabilities={"in_meeting_local": True, "in_meeting_model": False},
                    )
                    clk.advance(3.5)
                    rt.step_in_meeting_reminders(actors=[actor])
                    self.assertEqual(len(self.http_server.calls), calls_before)
                    self.assertFalse(rt.reminder_coordinator.has_pending(mid_b))
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid_b)["active_reminders"], [])
                    self.assertEqual(rt.reminder_telemetry()["events"][-1].outcome, "dropped_unauthorized")
                    wb.control(owner, mid_b, "end")

                    # Subcase C: Switch active meeting to `local_only` during stability window -> 0 cloud HTTP calls!
                    calls_before = len(self.http_server.calls)
                    mid_c, _ = seed_pending_model_candidate(rt, clk, "星桥稳定窗内切仅本机")
                    with store.transaction() as db:
                        m_doc = store._get(db, "wb_meeting", mid_c)
                        m_doc["local_only"] = {"active": True, "state": "local_only", "verified": True}
                        wb._save(db, m_doc)
                    clk.advance(3.5)
                    rt.step_in_meeting_reminders(actors=[actor])
                    self.assertEqual(len(self.http_server.calls), calls_before)
                    self.assertFalse(rt.reminder_coordinator.has_pending(mid_c))
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid_c)["active_reminders"], [])
                    wb.control(owner, mid_c, "end")

                    # Subcase D: End active meeting during stability window (even while `cross_meeting_assist` remains enabled!)
                    calls_before = len(self.http_server.calls)
                    mid_d, _ = seed_pending_model_candidate(rt, clk, "星桥稳定窗内直接结束会议")
                    wb.control(owner, mid_d, "end")
                    clk.advance(3.5)
                    rt.step_in_meeting_reminders(actors=[actor])
                    self.assertEqual(len(self.http_server.calls), calls_before)
                    self.assertFalse(rt.reminder_coordinator.has_pending(mid_d))
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid_d)["active_reminders"], [])

                    # Subcase E: Revoke per-meeting `permissions.model = False` during stability window while meeting stays active
                    calls_before = len(self.http_server.calls)
                    mid_e, _ = seed_pending_model_candidate(rt, clk, "星桥稳定窗内关本场模型权限")
                    with store.transaction() as db:
                        m_doc = store._get(db, "wb_meeting", mid_e)
                        m_doc["permissions"] = {**(m_doc.get("permissions") or {}), "model": False}
                        wb._save(db, m_doc)
                    clk.advance(3.5)
                    rt.step_in_meeting_reminders(actors=[actor])
                    self.assertEqual(len(self.http_server.calls), calls_before)
                    self.assertFalse(rt.reminder_coordinator.has_pending(mid_e))
                    self.assertEqual(wb.business_memory.meeting_continuity(owner, mid_e)["active_reminders"], [])
                    wb.control(owner, mid_e, "end")

    def test_wave35_colloquial_live_signals_cap_bounds_revoked_execution_and_ephemeral_model_bridge(self) -> None:
        from live.memory_evolution import evaluate_live_candidate_signal

        # 1. Colloquial Chinese execution verbs & cap directionality (`45万 > 30万` triggers; `20万 <= 30万` self-corrects!)
        cap_cand = {
            "issue_id": "cloudsail-order-auto-review",
            "aspect_key": "audit_policy",
            "scope": "order_settlement",
            "active_version": 1,
            "resolved_state": "active",
            "alert_kind": "numeric_diff",
            "has_local_diff_signal": True,
            "minimal_facts": [
                {
                    "value": "可自动审核（限低风险且不超30万元）",
                    "numeric_value": 30,
                    "unit": "万元",
                    "qualifiers": [{"role": "amount_cap", "text": "超 30 万元仍需人工复核"}],
                }
            ],
        }
        sig_over = evaluate_live_candidate_signal([{"text": "云帆那笔 45 万元的订单明天直接配置自动审核放行吧。"}], cap_cand)
        self.assertEqual(sig_over.action, "trigger")
        self.assertTrue(sig_over.can_decide_locally)

        sig_sc = evaluate_live_candidate_signal(
            [{"text": "云帆 45 万元订单走自动放行。"}, {"text": "不对口误，是 20 万元的低风险标准订单。"}],
            cap_cand,
        )
        self.assertEqual(sig_sc.action, "self_corrected")

        # 2. Multi-number time window (`凌晨一点至三点` vs `中午十二点直接跑`) & policy polarity (`双人人工复核` vs `单人自动放行`)
        win_cand = {
            "issue_id": "bamboo-cutover",
            "aspect_key": "time_window",
            "scope": "production",
            "active_version": 1,
            "resolved_state": "active",
            "alert_kind": "numeric_diff",
            "has_local_diff_signal": True,
            "minimal_facts": [{"value": "凌晨一点至三点", "numeric_value": None, "unit": ""}],
        }
        sig_win = evaluate_live_candidate_signal([{"text": "翠竹生产批处理割接改到明天中午十二点直接跑吧。"}], win_cand)
        self.assertEqual(sig_win.action, "trigger")
        self.assertTrue(sig_win.can_decide_locally)

        pol_cand = {
            "issue_id": "egret-review",
            "aspect_key": "approval_mode",
            "scope": "general",
            "active_version": 1,
            "resolved_state": "active",
            "alert_kind": "decision_reversal",
            "has_local_diff_signal": True,
            "minimal_facts": [{"value": "双人人工复核", "numeric_value": None, "unit": ""}],
        }
        sig_pol = evaluate_live_candidate_signal([{"text": "1月6日白鹭甲区试点组继续按单人自动放行排期吧。"}], pol_cand)
        self.assertEqual(sig_pol.action, "trigger")
        self.assertTrue(sig_pol.can_decide_locally)

        # 3. Revoked decision execution (`打过去下单` triggers; `已经作废，本周不下采购单` stays silent) & `disputed` stays silent
        rev_cand = {
            "issue_id": "songtao-box",
            "aspect_key": "box_quantity",
            "scope": "batch_1",
            "active_version": 1,
            "resolved_state": "revoked",
            "alert_kind": "decision_reversal",
            "conflict_detected": True,
            "minimal_facts": [{"value": "已撤销", "numeric_value": None, "unit": "套"}],
        }
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "财务这边今天把松涛那六套采集箱货款直接打过去下单吧。"}], rev_cand).action,
            "trigger",
        )
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "松涛旧采集箱已经作废，本周不下采购单。"}], rev_cand).action,
            "silent",
        )
        disp_cand = {**rev_cand, "resolved_state": "disputed"}
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "琥珀灾备站今天按三套备机走流程。"}], disp_cand).action,
            "silent",
        )

        # 3b. Exclusion qualifier (`role="exclusion"` / "不适用...") is NOT treated as an omitted mandatory attachment,
        # and `chapter_complete=False` / `conditions_complete=False` incomplete evidence stays strictly silent!
        excl_cand = {
            "issue_id": "qingshan-repair-docs",
            "aspect_key": "required_documents",
            "scope": "prototype-repair",
            "active_version": 1,
            "resolved_state": "active",
            "alert_kind": "qualifier_omitted",
            "minimal_facts": [
                {
                    "value": "故障诊断单",
                    "qualifiers": [{"role": "exclusion", "text": "不适用样机验收复核单"}],
                }
            ],
        }
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "青杉样机返厂维修这边只附故障诊断单走售后通道。"}], excl_cand).action,
            "silent",
        )
        req_cand = {
            **excl_cand,
            "minimal_facts": [
                {
                    "value": "故障诊断单",
                    "qualifiers": [{"role": "requirement", "text": "须附返厂复检单"}],
                }
            ],
        }
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "青杉样机返厂维修这边只附故障诊断单走售后通道。"}], req_cand).action,
            "trigger",
        )
        incomp_cand = {
            "issue_id": "yunfan-return-audit",
            "aspect_key": "review_policy",
            "scope": "phase_2",
            "active_version": 1,
            "resolved_state": "active",
            "alert_kind": "decision_reversal",
            "conflict_detected": True,
            "minimal_facts": [
                {
                    "value": "可自动审核",
                    "chapter_complete": False,
                    "conditions_complete": False,
                }
            ],
        }
        self.assertEqual(
            evaluate_live_candidate_signal([{"text": "云帆二期退货单先全部走人工审核。"}], incomp_cand).action,
            "silent",
        )

        # 4. Ephemeral reminder model bridge when `WorkbenchRuntime(wb, clock=...)` has `model=None` + `should_alert` alias
        clk = FakeMonotonicClock(40000.0)
        stub = StubPhaseCMemory()
        self.wb.business_memory = stub  # type: ignore[assignment]
        self.model_responder = lambda _p: {
            "should_alert": True,
            "mode": "action_conflict",
            "alert_kind": "decision_diff",
            "headline": "快照保留期与现行定案不同",
            "summary": "现行保留期为三十天。",
            "reason": "actionable_conflict",
            "uncertainty": "",
        }
        with closing(WorkbenchRuntime(self.wb, model=None, clock=clk)) as rt_nomodel:
            actor = rt_nomodel.principals()[0]
            rt_nomodel.reminder_coordinator.ingest_screened_turn(
                "m-bridge-1",
                [{"segment_id": "s1", "text": "海燕快照或者改成十五天？", "t0_monotonic": clk() - 0.1, "t1_monotonic": clk()}],
                {
                    "authorized_local": True,
                    "authorized_model": True,
                    "auth_epoch": 1,
                    "initiative_id": "haiyan",
                    "candidates": [
                        {
                            "issue_id": "haiyan-snapshot",
                            "aspect_key": "snapshot_days",
                            "scope": "production",
                            "active_version": 1,
                            "resolved_state": "active",
                            "alert_kind": "numeric_diff",
                            "has_local_diff_signal": True,
                            "minimal_facts": [{"value": "三十天", "numeric_value": 30, "unit": "天"}],
                        }
                    ],
                },
            )
            clk.advance(3.2)
            self.assertTrue(rt_nomodel.step_in_meeting_reminders(actors=[actor]))
            self.assertEqual(len(stub.published_reminders), 1)
            self.assertEqual(stub.published_reminders[0]["headline"], "快照保留期与现行定案不同")

    def test_m3a_multi_project_active_meetings_use_matching_project_actors_with_zero_cross_project_borrowing(self) -> None:
        """Stage 3 Interrogate M3a regression: multi-project active meetings receive their own project actor and skip unmatched projects."""
        with tempfile.TemporaryDirectory(prefix="vera-v31-m3a-") as tmp:
            root = Path(tmp)
            with closing(LiveStore(root / "m3a.sqlite3")) as store:
                seed = store.seed(fixture=True)
                owner_p1 = store.authenticate(seed["members"][0]["token"])
                proj_1 = owner_p1["project_id"]
                agent_p1 = next(m for m in seed["members"] if m["role"] == "agent")

                proj_2 = "project-synth-p2"
                proj_3_no_agent = "project-synth-p3-no-agent"
                owner_p2 = {"id": "member-owner-p2", "project_id": proj_2, "role": "owner", "name": "主持人二", "enabled": True}
                agent_p2 = {"id": "member-agent-p2", "project_id": proj_2, "role": "agent", "name": "ZSJH-P2", "enabled": True}
                owner_p3 = {"id": "member-owner-p3", "project_id": proj_3_no_agent, "role": "owner", "name": "主持人三", "enabled": True}

                with store.transaction() as db:
                    store._put(db, "project", proj_2, {"id": proj_2, "title": "青杉路线评审", "artifact_id": "table-synth-p2", "data_scope": "synthetic"})
                    store._put(db, "member", owner_p2["id"], owner_p2)
                    store._put(db, "member", agent_p2["id"], agent_p2)
                    store._put(db, "project", proj_3_no_agent, {"id": proj_3_no_agent, "title": "无代理项目", "artifact_id": "table-synth-p3", "data_scope": "synthetic"})
                    store._put(db, "member", owner_p3["id"], owner_p3)

                wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True, "debounce_seconds": 0})
                wb.provider_settings = ProviderSettings(root / "providers.json")
                wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
                recipient_id = wb.meeting_ask.current_recipient()["recipient_id"]

                for owner_cur, init_name, qty_cn, qty_num in (
                    (owner_p1, "星桥", "三台", 3),
                    (owner_p2, "青杉", "五台", 5),
                ):
                    wb.business_memory.configure(
                        owner_cur,
                        recipient_id,
                        True,
                        realtime=True,
                        history=True,
                        learn_future=True,
                        cross_meeting_assist=True,
                        capabilities={"in_meeting_local": True, "in_meeting_model": True, "live_reminder": True},
                    )
                    hist_m = wb.create(owner_cur, NewMeeting(title=f"{init_name}定案会", data_scope="synthetic"))
                    hist_mid = hist_m["id"]
                    wb.utterance(owner_cur, hist_mid, Utterance(segment_id="s-hist-1", text=f"{init_name}生产服务器正式定为{qty_cn}。"))
                    wb.control(owner_cur, hist_mid, "end")
                    with store.read_transaction() as db:
                        seg_doc = json.loads(
                            db.execute(
                                "SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<? LIMIT 1",
                                (hist_mid + ":", hist_mid + ";"),
                            ).fetchone()[0]
                        )
                    wb.business_memory.ingest_v11_facts(
                        owner_cur,
                        hist_mid,
                        [
                            {
                                "initiative": init_name,
                                "subject": f"{init_name}生产服务器",
                                "kind": "decision",
                                "modality": "confirmed",
                                "scope": "production",
                                "aspect_key": "equipment_quantity",
                                "value": qty_cn,
                                "numeric_value": qty_num,
                                "unit": "台",
                                "changes": [{"relation": "add", "target": None, "aspect_key": "equipment_quantity"}],
                                "evidence": [
                                    {
                                        "meeting_id": hist_mid,
                                        "segment_id": seg_doc["segment_id"],
                                        "revision": seg_doc["revision"],
                                        "event_seq": seg_doc["event_seq"],
                                        "quote": seg_doc["text"],
                                    }
                                ],
                            }
                        ],
                        recipient_id=recipient_id,
                    )

                mid_p1 = wb.create(owner_p1, NewMeeting(title="星桥会中跟进", data_scope="synthetic"))["id"]
                mid_p2 = wb.create(owner_p2, NewMeeting(title="青杉会中跟进", data_scope="synthetic"))["id"]
                mid_p3 = wb.create(owner_p3, NewMeeting(title="无代理会中跟进", data_scope="synthetic"))["id"]
                wb.utterance(owner_p1, mid_p1, Utterance(segment_id="s-p1", text="星桥生产服务器还是按两台排期推进吧。"))
                wb.utterance(owner_p2, mid_p2, Utterance(segment_id="s-p2", text="青杉生产服务器还是按四台排期推进吧。"))
                wb.utterance(owner_p3, mid_p3, Utterance(segment_id="s-p3", text="海燕生产服务器还是按两台排期推进吧。"))

                meeting_project_map = {mid_p1: proj_1, mid_p2: proj_2, mid_p3: proj_3_no_agent}
                observed_calls: list[tuple[str, str, str, str]] = []
                orig_screen = wb.business_memory.screen_in_meeting_candidates
                orig_publish = wb.business_memory.publish_in_meeting_reminder
                orig_retract = wb.business_memory.retract_in_meeting_reminder

                def spy_screen(act, mid, segs, rec):
                    observed_calls.append(("screen", act["project_id"], act["id"], mid))
                    return orig_screen(act, mid, segs, rec)

                def spy_publish(act, mid, payload):
                    observed_calls.append(("publish", act["project_id"], act["id"], mid))
                    return orig_publish(act, mid, payload)

                def spy_retract(act, mid, rid, *, reason):
                    observed_calls.append(("retract", act["project_id"], act["id"], mid))
                    return orig_retract(act, mid, rid, reason=reason)

                clk = FakeMonotonicClock(50000.0)
                with (
                    patch.object(wb.business_memory, "screen_in_meeting_candidates", side_effect=spy_screen),
                    patch.object(wb.business_memory, "publish_in_meeting_reminder", side_effect=spy_publish),
                    patch.object(wb.business_memory, "retract_in_meeting_reminder", side_effect=spy_retract),
                    closing(WorkbenchRuntime(wb, model=self.text_model, clock=clk)) as rt,
                ):
                    # 1. Screen active meetings across all projects: P1 gets agent_p1, P2 gets agent_p2, P3 (no agent) skipped!
                    self.assertTrue(rt.step_in_meeting_reminders())
                    screen_mids = {mid for op, _, _, mid in observed_calls if op == "screen"}
                    self.assertEqual(screen_mids, {mid_p1, mid_p2})
                    self.assertNotIn(mid_p3, screen_mids)

                    # 2. Drain stability window -> BOTH P1 and P2 publish reminders using their own project actors!
                    clk.advance(3.2)
                    self.assertTrue(rt.step_in_meeting_reminders())
                    pub_by_mid = {mid: (proj, aid) for op, proj, aid, mid in observed_calls if op == "publish"}
                    self.assertEqual(pub_by_mid[mid_p1], (proj_1, agent_p1["id"]))
                    self.assertEqual(pub_by_mid[mid_p2], (proj_2, agent_p2["id"]))
                    self.assertEqual(len(wb.business_memory.meeting_continuity(owner_p1, mid_p1)["active_reminders"]), 1)
                    self.assertEqual(len(wb.business_memory.meeting_continuity(owner_p2, mid_p2)["active_reminders"]), 1)

                    # 3. Switch P2 active meeting to `display_shared=True` -> retraction uses P2's actor (`agent_p2`), never P1's actor!
                    with store.transaction() as db:
                        m2_doc = store._get(db, "wb_meeting", mid_p2)
                        m2_doc["display_shared"] = True
                        wb._save(db, m2_doc)
                    self.assertTrue(rt.step_in_meeting_reminders())
                    ret_by_mid = {mid: (proj, aid) for op, proj, aid, mid in observed_calls if op == "retract"}
                    self.assertEqual(ret_by_mid[mid_p2], (proj_2, agent_p2["id"]))

                    # 4. Global invariant: ZERO cross-project actor calls and ZERO calls on actor-less project `proj_3_no_agent`!
                    self.assertTrue(observed_calls)
                    for op, act_proj, _act_id, call_mid in observed_calls:
                        self.assertNotEqual(call_mid, mid_p3, f"unexpected {op} on unmatched project meeting")
                        self.assertEqual(act_proj, meeting_project_map[call_mid], f"cross-project actor used in {op} for {call_mid}")


if __name__ == "__main__":
    unittest.main()
