"""Only synthetic, localhost requests. No external supplier, key or real charge."""

import json
import sqlite3
from http.server import BaseHTTPRequestHandler
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from tests.loopback_http import LoopbackThreadingHTTPServer

from live import minutes_budget as fee
from live.model_budget import ModelBudget
from live.workbench_contracts import MeetingPermissions
from live.workbench_runtime import TextModel, SUMMARY_ROLE
from tests import test_minutes_service as fixture


class MinutesBudget(TestCase):
    setUp = fixture.MinutesServiceTests.setUp
    get = fixture.MinutesServiceTests.get

    def pricing(self, limit, inp="1", out="1", currency="CNY"):
        current = self.get("/minutes/budget")
        return self.client.put(
            self.base + "/minutes/budget",
            headers=self.h,
            json=dict(
                expected_revision=current["revision"],
                currency=currency,
                limit=limit,
                input_per_million=inp,
                output_per_million=out,
            ),
        )

    def test_preflight_unknown_or_over_limit_do_not_start_lease(self):
        self.assertEqual(200, self.pricing("0.1", None, "2").status_code)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIn("价目", self.get("/minutes/budget")["paused_reason"])
        self.assertEqual(0, self.get("/minutes/budget")["attempts"])
        self.pricing("0.000001")
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIn("初始扫描", self.get("/minutes/budget")["paused_reason"])
        self.assertEqual(0, self.get("/minutes/budget")["attempts"])
        self.pricing("10")
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.assertIsNotNone(self.wb.summary_work(self.agent))

    def test_wire_guard_correction_unknown_usage_resume_and_reject_without_send(self):
        packets = []
        mode = ["known"]

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(s):
                packets.append(True)
                s.rfile.read(int(s.headers["Content-Length"]))
                data = {
                    "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]
                }
                if mode[0] == "known":
                    data["usage"] = {"prompt_tokens": 100, "completion_tokens": 50}
                raw = json.dumps(data).encode()
                s.send_response(200)
                s.send_header("Content-Length", str(len(raw)))
                s.end_headers()
                s.wfile.write(raw)

        http = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        t = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        ps = self.wb.provider_settings
        # Active model profile is pinned to this isolated receiver, never resolved
        # from a real user setting. All source data are fabricated for this test.
        model = ps.current.model.model_copy(
            update=dict(
                base_url=f"http://127.0.0.1:{http.server_port}",
                provider="openai_compatible",
                name="synthetic",
                api_key="",
                max_tokens=256,
            )
        )
        ps.current = ps.current.model_copy(update={"model": model})
        self.wb.meeting_ask.sync_recipient()
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True))
        self.pricing("10", "1", "2")
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        work = self.wb.summary_work(self.agent)
        meter = fee.Meter(self.wb, self.agent, work)
        svc = TextModel(
            ModelBudget(self.root / "local-requests.sqlite3", limit=20), model
        )
        self.addCleanup(svc.close)
        with fee.use(meter):

            def call(**extra):
                return svc.call(
                    SUMMARY_ROLE + "合成",
                    {"test": "Q"},
                    before_request=lambda: None,
                    before_dispatch=extra.get("gate", lambda: None),
                )

            self.assertEqual({}, call())
            cost = self.get("/minutes/budget")
            self.assertEqual("0.0002", cost["usage_cost"])
            self.assertEqual("0", cost["uncertain_hold"])
            self.pricing("0.000201", "1", "2")
            with self.assertRaises(fee.BudgetPause):
                call()
            self.assertEqual(1, len(packets))
            self.pricing("10", "1", "2")

            def revoked():
                raise PermissionError("撤回")

            with self.assertRaises(PermissionError):
                call(gate=revoked)
            self.assertEqual(1, len(packets))
            self.assertEqual(1, self.get("/minutes/budget")["attempts"])
            mode[0] = "no_usage"
            call()
            cost = self.get("/minutes/budget")
            self.assertEqual("0.0002", cost["usage_cost"])
            self.assertGreater(float(cost["uncertain_hold"]), 0)
            self.assertEqual(2, cost["attempts"])
            self.assertEqual(
                409, self.pricing("10", "1", "2", currency="USD").status_code
            )
            self.assertNotEqual(
                200,
                self.client.get(
                    self.base + "/minutes/budget", headers=self.mh
                ).status_code,
            )

    def test_unpriced_prior_usage_cannot_disappear_on_restart_or_switch(self):
        from tests.workbench_search_fixture import create_app

        self.assertIsNotNone(self.wb.summary_work(self.agent))
        model = self.wb.provider_settings.current.model
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            # Previous candidate request with inconclusive response. Only bounds,
            # never charges, survived. No external request is sent here.
            db.execute(
                "INSERT INTO wb_minutes_charge VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    m["project_id"],
                    self.mid,
                    "old",
                    fee.identity(model),
                    "held",
                    400,
                    200,
                    None,
                    None,
                    None,
                    0,
                ),
            )
        reopened = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        before = (
            reopened.test_client()
            .get(self.base + "/minutes/budget", headers=self.h)
            .json
        )
        self.assertEqual(1, before["unpriced_calls"])
        new = model.model_copy(update={"name": "other-synthetic"})
        ps = self.wb.provider_settings
        ps.current = ps.current.model_copy(update={"model": new})
        self.pricing("1", "2", "3")
        self.assertIn("早先请求", self.get("/minutes/budget")["paused_reason"])
        ps.current = ps.current.model_copy(update={"model": model})
        self.pricing("1", "2", "3")
        settled = self.get("/minutes/budget")
        self.assertEqual("0.0014", settled["uncertain_hold"])
        self.assertEqual("0", settled["usage_cost"])
        self.assertEqual(0, settled["unpriced_calls"])

    def test_transient_retry_backoff_only_when_nothing_was_dispatched(self):
        from live.minutes_budget import (
            before_send_retry,
            local_preflight,
            NotDispatched,
        )

        waits = []
        calls = []

        def f():
            calls.append(1)
            if len(calls) < 3:
                raise sqlite3.OperationalError("database is locked")
            return "reserved"

        self.assertEqual(
            "reserved", before_send_retry(lambda: local_preflight(f), wait=waits.append)
        )
        self.assertEqual([2, 8], waits)
        waits.clear()

        def always():
            raise sqlite3.OperationalError("database is locked")

        with self.assertRaises(NotDispatched):
            before_send_retry(lambda: local_preflight(always), wait=waits.append)
        self.assertEqual([2, 8], waits)
        waits.clear()
        with self.assertRaises(TimeoutError):
            before_send_retry(
                lambda: (_ for _ in ()).throw(TimeoutError()), wait=waits.append
            )
        self.assertEqual([], waits)
