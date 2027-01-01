import ast
import inspect
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from live import business_memory, memory_evolution
from live.speech_workbench import SpeechWorkbench
from live.store import LiveError
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class TestV21DebloatFences(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.app = create_app(
                self.root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": self.root / "meetings",
                    "WORKBENCH_CAPABILITIES": {
                        "audio_enabled": True,
                        "claim_audit_enabled": True,
                        "live_asr_refinement": True,
                        "debounce_seconds": 0.0,
                    },
                    "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
                },
            )
        self.wb = self.app.extensions["workbench"]
        members = self.wb.store.seed(fixture=True)["members"]
        self.owner = self.wb.store.authenticate(members[0]["token"])
        self.agent = self.wb.store.authenticate(members[-1]["token"])
        self.owner_h = {"Authorization": "Bearer " + members[0]["token"]}
        self.client = self.app.test_client()

        draft = self.app.extensions["workbench_settings"].current.model_dump()
        draft["model"].update(
            enabled=True,
            provider="openai_compatible",
            base_url="http://127.0.0.1:9/v1",
            name="synthetic-chat-v1",
            api_key="synthetic-key",
        )
        draft["search"].update(enabled=False, use_model_key=False)
        resp = self.client.put("/live/v2/settings", headers=self.owner_h, json=draft)
        self.assertEqual(resp.status_code, 200)
        self.model_recipient = self.client.get(
            "/live/v2/home", headers=self.owner_h
        ).get_json()["capabilities"]["model_consent"]["recipient_id"]

    def _create_meeting(self, title: str) -> str:
        created = self.wb.create(
            self.owner,
            NewMeeting(
                title=title,
                data_scope="real",
                input_kind="live",
                permissions={
                    "model": True,
                    "model_recipient": self.model_recipient,
                    "search": False,
                    "auto_search": False,
                    "auto_summary": True,
                },
            ),
            require_recipient=True,
        )
        return created["id"]

    def test_zero_dynamic_speech_wrappers_and_single_cn_int_parser(self):
        self.assertNotIn("__init_subclass__", vars(SpeechWorkbench))
        self.assertFalse(getattr(Workbench, "_local_only_fences_installed", False))
        wrapped = [
            key
            for key, value in vars(Workbench).items()
            if inspect.isfunction(value)
            and hasattr(value, "__wrapped__")
            and Path(value.__code__.co_filename).name == "speech_workbench.py"
        ]
        self.assertEqual(wrapped, [])
        self.assertIs(business_memory._parse_cn_int, memory_evolution._parse_cn_int)
        live_dir = Path(__file__).resolve().parents[1] / "live"
        cn_defs = [
            (p.name, node.lineno)
            for p in sorted(live_dir.glob("*.py"))
            for node in ast.walk(ast.parse(p.read_text()))
            if isinstance(node, ast.FunctionDef) and node.name == "_parse_cn_int"
        ]
        self.assertEqual(len(cn_defs), 1, cn_defs)

    def test_explicit_fences_preserve_local_only_isolation_and_non_starving_summary_queue(self):
        m1 = self._create_meeting("合成受限会A")
        m2 = self._create_meeting("合成正常会B")
        self.wb.utterance(self.owner, m1, Utterance(text="会前正常讨论参数口径。", segment_id="seg-pre", revision=1))
        self.wb.switch_to_local_only(self.owner, m1, reason="manual")
        self.wb.utterance(self.owner, m1, Utterance(text="仅本机期间的内部底价讨论。", segment_id="seg-priv", revision=1))

        self.assertIn("仅本机", self.wb.blocked_reason(self.wb.snapshot(self.owner, m1)["meeting"]))
        with self.assertRaises(LiveError) as ctx_audit:
            self.wb.run_claim_audit(self.owner, m1)
        self.assertEqual(ctx_audit.exception.status, 409)

        self.wb.utterance(self.owner, m2, Utterance(text="正常会议确认下周二交付回归清单。", segment_id="seg-b1", revision=1))
        self.wb.control(self.owner, m1, "end")
        self.wb.control(self.owner, m2, "end")

        # Force m1 summary back to pending to verify summary_work cancels m1 in-place AND immediately claims m2
        # in the same poll cycle without starving m2.
        with self.wb.store.transaction() as db:
            raw1 = self.wb._hydrate_meeting_summary(db, self.wb._meeting(db, self.owner, m1, True))
            raw1.setdefault("summary", {})["state"] = "pending"
            self.wb._save(db, raw1)
            raw2 = self.wb._hydrate_meeting_summary(db, self.wb._meeting(db, self.owner, m2, True))
            if raw2.get("summary", {}).get("state") != "pending":
                self.wb._queue_summary(db, raw2, "fp-test")
                self.wb._save(db, raw2)

        claimed = self.wb.summary_work(self.agent)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["meeting"]["id"], m2)
        with self.wb.store.read_transaction() as db:
            after1 = self.wb._hydrate_meeting_summary(db, self.wb._meeting(db, self.owner, m1))
            self.assertNotEqual(after1.get("summary", {}).get("state"), "pending")
            self.assertNotEqual(after1.get("summary", {}).get("state"), "running")

    def test_coordinator_and_refiner_work_skip_restricted_without_nested_tx_or_starvation(self):
        m1 = self._create_meeting("合成受限恢复会")
        m2 = self._create_meeting("合成就绪工作会")
        self.wb.switch_to_local_only(self.owner, m1, reason="manual")
        self.wb.utterance(self.owner, m1, Utterance(text="仅本机期间受限发言不外发。", segment_id="seg-r1", revision=1))
        self.wb.resume_local_only(
            self.owner,
            m1,
            resume_text_model=True,
            resume_cloud_audio=False,
            model_recipient=self.model_recipient,
        )
        # Rewind cursors on m1 to simulate unread restricted-only segments sitting ahead of m2
        with self.wb.store.transaction() as db:
            raw1 = self.wb._meeting(db, self.owner, m1, True)
            raw1["coordinator_cursor"] = 0
            raw1["coordinator_state"] = "pending"
            raw1["refiner_cursor"] = 0
            self.wb._save(db, raw1)

        self.wb.utterance(self.owner, m2, Utterance(text="三号线换热器压差需要核对设计标准上限。", segment_id="seg-c2", revision=1))

        active_tx_depth = 0
        max_tx_depth = 0
        orig_tx = self.wb.store.transaction

        from contextlib import contextmanager

        @contextmanager
        def tracked_tx():
            nonlocal active_tx_depth, max_tx_depth
            active_tx_depth += 1
            max_tx_depth = max(max_tx_depth, active_tx_depth)
            try:
                with orig_tx() as db:
                    yield db
            finally:
                active_tx_depth -= 1

        with patch.object(self.wb.store, "transaction", side_effect=tracked_tx):
            c_work = self.wb.coordinator_work(self.agent)
            self.assertIsNotNone(c_work)
            self.assertEqual(c_work["meeting"]["id"], m2)
            # Release m2 coordinator_state so refiner_work can also inspect m1 -> m2
            with orig_tx() as db:
                raw2 = self.wb._meeting(db, self.owner, m2, True)
                raw2["coordinator_state"] = "idle"
                self.wb._save(db, raw2)
                raw1 = self.wb._meeting(db, self.owner, m1, True)
                self.assertGreater(raw1["coordinator_cursor"], 0)
                self.assertEqual(raw1["coordinator_state"], "idle")
            r_work = self.wb.refiner_work(self.agent)
            self.assertIsNotNone(r_work)
            self.assertEqual(r_work["meeting"]["id"], m2)

        self.assertEqual(max_tx_depth, 1, "coordinator_work/refiner_work must not open nested write transactions")


if __name__ == "__main__":
    unittest.main()
