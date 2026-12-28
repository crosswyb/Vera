"""Synthetic, offline transport tests at the minutes lease, fee and request boundaries."""

from collections import Counter
import json
from pathlib import Path
import sqlite3
import ssl
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import requests

from live import minutes_budget as fees
from live.failure_diagnostics import RequestOutcomeUnknown
from live.model_budget import ModelBudget
from live.store import LiveError
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import SUMMARY_ROLE, TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


def do_handshake(*args, **kwargs):
    raise requests.exceptions.SSLError(ssl.SSLEOFError(8, "private-fixture"))


def response(span=1, *, invalid=False, status=200):
    result = {} if invalid else {"coverage": [span], "claims": []}
    res = requests.Response()
    res.status_code = status
    res._content = json.dumps({
        "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 25},
    }).encode()
    res._content_consumed = True
    return res


class MinutesTransportTests(TestCase):
    def launch(self, count=1, *, limit=40):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = create_app(root / "app.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "minutes_v2": True},
        })
        self.wb = wb = app.extensions["workbench"]
        self.client = app.test_client()
        self.addCleanup(wb.store.close)
        self.owner, _, _, self.agent = [
            wb.store.authenticate(m["token"]) for m in wb.store.seed(fixture=True)["members"]
        ]
        ps = wb.provider_settings
        profile = ps.current.model.model_copy(update={
            "provider": "openai_compatible", "name": "synthetic", "api_key": "",
            "base_url": "https://127.0.0.1:1/fixture",
        })
        ps.current = ps.current.model_copy(update={"model": profile})
        wb.meeting_ask.sync_recipient()
        self.mid = wb.create(self.owner, NewMeeting(title="合成讨论", data_scope="synthetic"))["id"]
        for i in range(count):
            wb.utterance(self.owner, self.mid, Utterance(text=f"合成发言第{i + 1}段。", segment_id=f"s{i}"))
        wb.control(self.owner, self.mid, "end")
        self.work = wb.summary_work(self.agent)
        self.assertTrue(self.work["minutes_v2_requested"])
        # These tests exercise the parallel evidence review transport.
        self.work["draft_only"] = False
        self.work.update(max_workers=2, rate_limit_base_delay=0)
        self.budget = ModelBudget(root / "requests.sqlite3", limit=limit)
        self.addCleanup(self.budget.close)
        self.model = TextModel(self.budget, profile)
        self.runtime = WorkbenchRuntime(wb, model=self.model)
        self.addCleanup(self.runtime.close)
        self.calls = []
        self.lock = threading.Lock()

    def exercise(self, send, *, pause=None):
        def deliver(session, req, **kwargs):
            with self.lock:
                self.calls.append((session, req.body))
                index = len(self.calls)
            return send(index, json.loads(json.loads(req.body)["messages"][-1]["content"]))

        with patch("requests.Session.send", autospec=True, side_effect=deliver), \
                patch("live.minutes_pipeline.batches", lambda catalogue: [[i] for i in catalogue]), \
                patch("live.workbench_runtime.time", wraps=time) as clock:
            if pause:
                clock.sleep.side_effect = pause
            self.runtime._summarize(self.agent, self.work)
        with sqlite3.connect(self.budget.path) as db:
            self.usage = [json.loads(u) if u else {} for u, in db.execute("SELECT usage FROM requests ORDER BY id")]
        with self.wb.store.read_transaction(fenced=True) as db:
            self.summary = self.wb.store._get(db, "wb_meeting", self.mid)["summary"]
            self.charges = dict(db.execute(
                "SELECT state,count(*) FROM wb_minutes_charge WHERE mid=? GROUP BY state", (self.mid,)))
            self.pages = db.execute(
                "SELECT count(*) FROM wb_minutes_page WHERE mid=?", (self.mid,)).fetchone()[0]
        self.attempt = self.summary["attempt"]
        self.assertNotIn("private-fixture", json.dumps([self.usage, self.summary]))

    def test_readable_markdown_without_json_is_metered_once_without_creating_facts(self):
        self._assert_plain_draft("## 会议决定\n- 保留合成方案。")

    def test_plain_draft_may_begin_with_a_conclusion_before_headings(self):
        self._assert_plain_draft("先试用，暂缓公开上线。\n\n## 后续工作\n- 收集反馈。")

    def _assert_plain_draft(self, markdown):
        self.launch()
        self.work["draft_only"] = True
        def send(index, data):
            self.assertEqual({"transcript"}, set(data))
            res = response()
            value = res.json()
            value["choices"][0]["message"]["content"] = markdown
            res._content = json.dumps(value).encode()
            return res
        self.exercise(send)
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual({"metered": 1}, self.charges)
        self.assertEqual(1, len(self.calls))
        self.assertNotIn("minutes_v2_revision", self.summary)

    def test_stop_during_transport_settles_the_received_usage_without_sending_again(self):
        self.launch()
        stopped = []
        def send(index, data):
            result = self.client.post(
                f"/live/v2/meetings/{self.mid}/minutes/runs/cancel",
                headers={"Authorization": "Bearer fixture-owner-0"},
                json={"generation": self.work["meeting"]["summary"]["generation"]},
            )
            stopped.append(result.status_code)
            return response()
        self.exercise(send)
        self.assertEqual([200], stopped)
        self.assertEqual({"metered": 1}, self.charges)
        self.assertEqual("outcome_unknown", self.summary["state"])
        self.assertEqual(0, self.pages)
        self.assertEqual(409, self.client.post(
            f"/live/v2/meetings/{self.mid}/summary", headers={"Authorization": "Bearer fixture-owner-0"},
            json={"regenerate": True},
        ).status_code)
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_stop_after_headers_before_lost_body_still_requires_resend_confirmation(self):
        self.launch()
        url = f"/live/v2/meetings/{self.mid}/minutes/runs"
        headers = {"Authorization": "Bearer fixture-owner-0"}
        generation = self.work["meeting"]["summary"]["generation"]
        states = []

        def read(*args):
            states.append(self.client.post(url + "/cancel", headers=headers, json={"generation": generation}).json)
            raise requests.ReadTimeout()

        def send(index, data):
            res = response()
            res.iter_content = read
            return res

        self.exercise(send)
        self.assertEqual([{"state": "outcome_unknown"}], states)
        self.assertEqual({"held": 1}, self.charges)
        self.assertEqual(409, self.client.post(url, headers=headers, json={}).status_code)

    def test_only_the_correction_reconnects_after_a_received_invalid_answer(self):
        self.launch()
        self.exercise(lambda i, _: do_handshake() if i == 2 else response(invalid=i == 1))
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual([False, True, True, False], [u["correction"] for u in self.usage])
        self.assertEqual("not_sent", self.usage[1]["state"])
        diagnostic = self.usage[1]["diagnostic"]
        self.assertEqual(("tls_handshake", 2), (diagnostic["transport_phase"], diagnostic["request_id"]))
        self.assertNotEqual(self.calls[0][1], self.calls[1][1])
        self.assertEqual(self.calls[1][1], self.calls[2][1])
        self.assertIsNot(self.calls[1][0], self.calls[2][0])
        self.assertNotIn(self.calls[1][0], self.model.sessions.sessions)
        self.assertEqual({"metered": 3}, self.charges)

    def test_no_ack_after_two_interruptions_is_not_a_rejected_answer(self):
        self.launch()
        self.exercise(lambda *_: do_handshake())
        self.assertEqual(("failed", "request_failed"), (self.summary["state"], self.summary["error"]))
        self.assertEqual(("not_dispatched", 2), (self.attempt["dispatch"], self.attempt["request_no"]))
        self.assertEqual(["not_sent", "not_sent"], [u["state"] for u in self.usage])
        self.assertEqual("minutes_handshake_not_sent", self.summary["error_details"]["code"])
        self.assertEqual({}, self.charges)
        self.assertEqual(0, self.pages)

    def test_real_unknown_beats_parallel_handshake_even_if_the_latter_arrives_last(self):
        self.launch(2)
        barrier = threading.Barrier(2, timeout=5)
        sent = threading.Event()
        def send(_, data):
            barrier.wait()
            if data["segments"][0]["span"] == 2:
                sent.set()
                raise requests.ReadTimeout("private-fixture")
            self.assertTrue(sent.wait(3))
            do_handshake()
        self.exercise(send)
        self.assertEqual("outcome_unknown", self.summary["state"])
        self.assertEqual("unknown", self.attempt["dispatch"])
        self.assertEqual({"held": 1}, self.charges)
        self.assertEqual(["not_sent", "outcome_unknown"], sorted(u["state"] for u in self.usage))
        self.assertEqual(2, len(self.calls))

    def test_two_parallel_reconnections_preserve_coverage_and_own_their_tickets(self):
        self.launch(2)
        barrier = threading.Barrier(2, timeout=5)
        seen = Counter()
        def send(_, data):
            span = data["segments"][0]["span"]
            key = data["pass"], span
            with self.lock:
                seen[key] += 1
                first = seen[key] == 1
            if key[0] == "review" and first:
                barrier.wait()
                do_handshake()
            return response(span)
        self.exercise(send)
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual({("extract", 1): 1, ("extract", 2): 1, ("review", 1): 2, ("review", 2): 2}, seen)
        self.assertEqual(("dispatched", 6), (self.attempt["dispatch"], self.attempt["request_no"]))
        self.assertEqual({"metered": 4}, self.charges)
        self.assertEqual(2, sum(u.get("state") == "not_sent" for u in self.usage))

    def test_request_ceiling_is_not_refunded_after_unsent_handshake(self):
        self.launch(limit=1)
        self.exercise(lambda *_: do_handshake())
        self.assertEqual("budget_exhausted", self.summary["error"])
        self.assertEqual(1, len(self.calls))
        self.assertEqual("not_sent", self.usage[0]["state"])
        self.assertEqual({}, self.charges)

    def test_partial_response_does_not_trigger_a_reconnect_or_release_the_hold(self):
        self.launch()
        def read(*args):
            yield b'{"choices":'
            do_handshake()
        res = response()
        res.iter_content = read
        self.exercise(lambda *_: res)
        self.assertEqual("outcome_unknown", self.summary["state"])
        self.assertEqual("receiving", self.usage[0]["diagnostic"]["transport_phase"])
        self.assertEqual(1, len(self.calls))
        self.assertEqual({"held": 1}, self.charges)

    def test_missing_response_hook_and_saved_diagnostics_do_not_enable_retry(self):
        self.launch()
        meter = fees.Meter(self.wb, self.agent, self.work)
        with fees.use(meter), patch("requests.Session.send", side_effect=do_handshake) as send:
            with self.assertRaises(RequestOutcomeUnknown):
                self.model.call(SUMMARY_ROLE + "合成", {}, before_dispatch=lambda: None)
            send.assert_called_once()
        saved = RequestOutcomeUnknown(diagnostic={"code": "tls_handshake_interrupted"})
        with patch.object(self.model, "_call_once", side_effect=saved) as send:
            self.runtime._summarize(self.agent, self.work)
            send.assert_called_once()

    def test_reconnecting_does_not_restart_transient_rate_limit_retries(self):
        self.launch()
        self.work["rate_limit_max_retries"] = 1
        self.exercise(lambda i, _: do_handshake() if i == 2 else response(status=429))
        self.assertEqual([429, None, 429], [u.get("http_status") for u in self.usage])
        self.assertEqual("failed", self.summary["state"])
        self.assertEqual("dispatched", self.attempt["dispatch"])
        self.assertEqual({}, self.charges)

    def test_a_429_does_not_grant_a_second_reconnect_on_the_same_prompt(self):
        self.launch()
        self.exercise(lambda i, _: response(status=429) if i == 2 else do_handshake())
        self.assertEqual(("failed", "dispatched"), (self.summary["state"], self.attempt["dispatch"]))
        self.assertEqual(3, len(self.calls))
        self.assertEqual({}, self.charges)

    def test_preflight_lock_retries_are_shared_across_the_reconnect(self):
        self.launch()
        reserve = self.budget.reserve
        calls = []
        def busy():
            calls.append(1)
            if len(calls) == 2:
                return reserve()
            raise sqlite3.OperationalError("database is locked")
        with patch.object(fees, "LOCAL_DELAYS", (0, 0)), patch.object(self.budget, "reserve", busy):
            self.exercise(lambda *_: do_handshake())
        self.assertEqual(4, len(calls))  # Initial lock, handshake, two more locks, no new retry budget.
        self.assertEqual(1, len(self.calls))
        self.assertEqual({}, self.charges)

    def test_recovery_budget_is_shared_and_bounded_for_the_entire_run(self):
        self.launch(7)
        seen = Counter()
        def send(_, data):
            span = data["segments"][0]["span"]
            with self.lock:
                seen[span] += 1
                first = seen[span] == 1
            if first:
                do_handshake()
            return response(span)
        self.exercise(send)
        self.assertEqual("failed", self.summary["state"])
        self.assertEqual("minutes_handshake_not_sent", self.summary["error_details"]["code"])
        self.assertEqual(7, len(seen))
        self.assertLessEqual(len(self.calls), 13)
        self.assertGreaterEqual(len(self.calls), 12)
        self.assertEqual(7, sum(u.get("state") == "not_sent" for u in self.usage))
        self.assertNotIn("held", self.charges)

    def test_cancel_during_backoff_does_not_acquire_another_request(self):
        self.launch()
        self.exercise(lambda *_: do_handshake(), pause=lambda _: self.runtime.stop_event.set())
        self.assertEqual(1, len(self.calls))
        self.assertEqual({}, self.charges)
        self.assertEqual("not_dispatched", self.attempt["dispatch"])

    def test_grant_revocation_during_backoff_prevents_second_handoff(self):
        self.launch()
        def revoke(_):
            self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=False))
        self.exercise(lambda *_: do_handshake(), pause=revoke)
        self.assertEqual(1, len(self.calls))
        self.assertEqual("permission_revoked", self.summary["state"])
        self.assertEqual({}, self.charges)

    def test_replacement_profile_during_backoff_is_not_used(self):
        self.launch()
        def switch(_):
            ps = self.wb.provider_settings
            other = ps.current.model.model_copy(update={"base_url": "https://127.0.0.1:2/other"})
            ps.current = ps.current.model_copy(update={"model": other})
            self.wb.meeting_ask.sync_recipient()
        self.exercise(lambda *_: do_handshake(), pause=switch)
        self.assertEqual(1, len(self.calls))
        self.assertNotEqual("completed", self.summary["state"])
        self.assertEqual({}, self.charges)

    def test_ledger_failure_aborts_but_does_not_strand_an_unsent_fee(self):
        self.launch()
        with patch.object(self.budget, "record", side_effect=sqlite3.OperationalError("database is locked")):
            self.exercise(lambda *_: do_handshake())
        self.assertEqual(1, len(self.calls))
        self.assertEqual("failed", self.summary["state"])
        self.assertEqual({}, self.charges)

    def test_uncertain_fee_rollback_is_not_retried(self):
        self.launch()
        with patch.object(fees.Meter, "unused", side_effect=sqlite3.OperationalError("database is locked")):
            self.exercise(lambda *_: do_handshake())
        self.assertEqual(1, len(self.calls))
        self.assertEqual("failed", self.summary["state"])
        self.assertEqual({"held": 1}, self.charges)

    def test_only_current_unsettled_ticket_may_be_released(self):
        self.launch()
        meter = fees.Meter(self.wb, self.agent, self.work)
        profile = self.model.config
        payload = profile.payload(SUMMARY_ROLE, {}, summary=True)
        settled = meter.reserve(profile, payload)
        meter.settle(settled, {"prompt_tokens": 1, "completion_tokens": 1})
        before = meter.reserve(profile, payload)
        with self.assertRaises(LiveError):
            meter.unused(settled, require_held=True)
        self.exercise(lambda *_: do_handshake())
        self.assertEqual({"metered": 1, "held": 1}, self.charges)
        meter.unused(before, require_held=True)
