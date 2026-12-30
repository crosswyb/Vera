"""V3.1 Phase B persistence, v10/v11 dual-read, cross-gen retirement, build-93 takeover, and Ask settlement tests.

Covers F1, F2, F3, F5, §02, §07.4, §10.1–10.3, §11.1–11.3, M21, M23, M35–M39, M42, M44, M50, and M55.
All fixtures are 100% synthetic (星桥 / 青杉 / 蓝鲸); all HTTP stubs use LoopbackThreadingHTTPServer.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from pydantic import ValidationError

from live.business_memory import (
    BusinessMemory,
    _CONTROL,
    _ENTRY,
    _FACT,
    _FACT_JOB,
    _FORGOTTEN,
    _ISSUE,
    _JOB,
    _LOOKUP,
)
from live.meeting_ask import MeetingAsk
from live.memory_evolution import V10_ALLOWED_STORED_STATUSES
from live.memory_learning_quality import (
    MEMORY_EVOLUTION_V2_ENV,
    QUALITY_REVISION,
    REVIEW_PIPELINE,
    V11_REVIEW_PIPELINE,
)
from live.provider_settings import ModelService, ProviderSettings, SearchService, Services
from live.store import LiveStore
from live.transcript_refiner import collect_speech_hotwords
from live.workbench import Workbench
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    MeetingPermissions,
    MeetingTimeUpdate,
    NewMeeting,
    TranscriptCorrection,
)
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app
from tests import test_workbench_ask_session as ask_fixture
from tests.loopback_http import LoopbackThreadingHTTPServer


WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FORMAL_BUILD93_ROOT = Path(
    os.environ.get("VERA_FORMAL_BUILD93_ROOT") or (WORKTREE_ROOT.parent / "formal-build93")
)


class MemoryV31Harness(unittest.TestCase):
    """Isolated per-test SQLite + LoopbackThreadingHTTPServer harness."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "v31.sqlite3"
        self.meetings_dir = self.root / "meetings"
        self.providers_path = self.root / "providers.json"

        self.server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), ask_fixture.CaptureModel)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.server.calls = []
        self.server.payloads = []
        self.server.on_call = lambda prompt: {"card_ids": [1]}
        Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self._env_patch = patch.dict(
            os.environ,
            {
                "ZSJH_LIVE_MODEL_ENDPOINT": self.base_url,
                "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                "ZSJH_LIVE_MODEL_NAME": "synthetic-v31-model",
                "ZSJH_LIVE_MODEL_API_KEY": "fixture-key",
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self._open_v31_stack(seed=True)

    def _open_v31_stack(self, *, seed=False):
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.meetings_dir,
                "WORKBENCH_SETTINGS_PATH": self.providers_path,
                "WORKBENCH_CAPABILITIES": {"memory_learning_quality_trial": True},
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self._safe_close_current)
        if seed:
            self.store.seed(title="合成演进验证域", fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.agent = self.runtime.principals()[0]
        self.project = self.owner["project_id"]
        self.memory = self.wb.business_memory
        self.recipient = self.runtime._recipient_for(self.runtime.model)

    def _safe_close_current(self):
        self._close_v31_stack()

    def _close_v31_stack(self):
        if getattr(self, "runtime", None) is not None:
            self.runtime.close()
            self.runtime = None
        if getattr(self, "wb", None) is not None and getattr(self.wb, "meeting_ask", None) is not None:
            self.wb.meeting_ask.close()
        if getattr(self, "store", None) is not None:
            self.store.close()
            self.store = None

    def api(self, method, path, data=None, status=200):
        resp = self.app.test_client().open(
            "/live/v2/" + path,
            method=method,
            headers={"Authorization": "Bearer fixture-owner-0"},
            json=data,
        )
        self.assertEqual(resp.status_code, status, resp.get_json())
        return resp.get_json()

    def enable_memory(self, *, cross_meeting_assist=True, learn_completed=False, learn_future=True):
        return self.memory.configure(
            self.owner,
            self.recipient,
            True,
            realtime=True,
            history=True,
            learn_completed=learn_completed,
            learn_future=learn_future,
            artifact_contract=1,
            cross_meeting_assist=cross_meeting_assist,
        )

    def create_ended_meeting(
        self,
        title,
        utterances,
        *,
        input_kind="live",
        occurred_at=None,
        time_source=None,
        time_trusted=None,
    ):
        kwargs = {"title": title, "input_kind": input_kind}
        if occurred_at is not None:
            kwargs["occurred_at"] = occurred_at
        if time_source is not None:
            kwargs["time_source"] = time_source
        if time_trusted is not None:
            kwargs["time_trusted"] = time_trusted
        meeting = self.wb.create(
            self.owner,
            NewMeeting(
                **kwargs,
                permissions=MeetingPermissions(model=True, auto_summary=False),
            ),
        )
        mid = meeting["id"]
        if input_kind == "audio_file":
            imp_id = f"imp-{mid[-8:]}"
            digest_hex = hashlib.sha256(f"{mid}:{title}".encode("utf-8")).hexdigest()
            self.wb.begin_import(
                self.agent,
                mid,
                AudioImport(
                    import_id=imp_id,
                    file_name=f"{imp_id}.m4a",
                    duration_ms=max(2000, len(utterances) * 2000),
                    bytes=4096,
                    provider="apple_local",
                    audio_digest=digest_hex,
                ),
            )
            for idx, text in enumerate(utterances, 1):
                self.wb.audio(
                    self.agent,
                    mid,
                    AudioEvent(
                        meeting_id=mid,
                        capture_epoch=imp_id,
                        stream_id=f"file-{imp_id}",
                        seq=idx,
                        type="transcript.final",
                        source="file",
                        occurred_at=occurred_at or "2026-12-30T10:00:00+08:00",
                        segment_id=f"s{idx}",
                        revision=1,
                        audio_start_ms=idx * 1000,
                        audio_end_ms=idx * 1000 + 700,
                        text=text,
                    ),
                )
            self.wb.finish_import(
                self.agent,
                mid,
                AudioImportFinish(import_id=imp_id, state="completed"),
            )
        else:
            for idx, text in enumerate(utterances, 1):
                self.wb.audio(
                    self.agent,
                    mid,
                    AudioEvent(
                        meeting_id=mid,
                        capture_epoch="ep1",
                        stream_id="system-ep1",
                        seq=idx,
                        type="transcript.final",
                        source="system",
                        occurred_at=occurred_at or "2026-11-25T14:30:00+08:00",
                        segment_id=f"s{idx}",
                        revision=1,
                        audio_start_ms=idx * 1000,
                        audio_end_ms=idx * 1000 + 700,
                        text=text,
                    ),
                )
        self.wb.control(self.owner, mid, "end")
        return mid

    def seed_v10_learned_card(self, mid, *, subject, key, text, scope="", effective_on="2026-11-08", quality_only=True):
        """Write an authentic v10 card with valid source + artifact receipt."""
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            config = self.memory._config(db, self.project)
            skey = f"{self.project}:{mid}"
            source = self.memory._authorize_source(db, skey, meeting, config, automatic=False)
            seg = self.memory._ordered_segments(db, mid)[0]
            ref = self.memory._learning_quote_reference(meeting, seg, 0, seg["text"])
            snap = self.memory._snapshot(db, meeting)
            item = {
                "kind": "rule",
                "subject": subject,
                "key": key,
                "scope": scope,
                "text": text,
                "aliases": [],
                "effective_on": effective_on,
            }
            group = {
                "meeting_id": mid,
                "explicit": True,
                "quotes": [ref],
                "meeting_date": effective_on,
                "meeting_at": meeting.get("ended_at") or meeting["created_at"],
                "aliases": [],
                "effective_on": effective_on,
                "dated_change": False,
                "grant_id": source["grant_id"],
                "grounded": True,
                "learning_revision": QUALITY_REVISION if quality_only else 3,
                "dependencies": {},
                **(
                    {
                        "snapshot": snap,
                        "details": [],
                        "review_topics": [],
                        "review_pipeline": REVIEW_PIPELINE,
                        "review_run": 1.0,
                        "review_candidate": "direct:0",
                        "published_at": int(time.time()),
                        "archive_used": False,
                        "archive_version": "",
                        "manual_versions": [],
                        "review_manual_refs": [],
                        "claim_evidence": [],
                        "artifact_claim": self.memory._artifact_claim(item),
                    }
                    if quality_only
                    else {}
                ),
            }
            entry = self.memory._new_entry(
                db, self.project, item, groups=[group], quality_only=quality_only,
            )
            return entry["id"]


class MeetingOriginalTimeAndUntrustedIsolationTest(MemoryV31Harness):
    """Deliverable 4 + F5 + M44 + M55: occurred_at / time_source / time_trusted & revision without overwriting created_at."""

    def test_meeting_time_contracts_and_revision_preserve_created_at(self):
        live_m = self.wb.create(self.owner, NewMeeting(title="星桥现场例会", input_kind="live"))
        self.assertTrue(live_m["time_trusted"])
        self.assertEqual(live_m["time_source"], "session_clock")
        self.assertEqual(live_m["time_precision"], "second")
        self.assertIsNotNone(live_m["occurred_at"])

        imp_m = self.wb.create(self.owner, NewMeeting(title="补导录音", input_kind="audio_file"))
        orig_created_at = imp_m["created_at"]
        self.assertFalse(imp_m["time_trusted"])
        self.assertEqual(imp_m["time_source"], "import_clock")
        self.assertIsNone(imp_m["occurred_at"])

        # Unverified file/copy/metadata time sources MUST reject time_trusted=True (fail-closed §03.4).
        for untrusted_src in ("file_ctime", "file_mtime", "filename_hint", "import_clock", "media_metadata", "unknown"):
            with self.assertRaises(ValidationError):
                NewMeeting(
                    title="伪造可信日期",
                    input_kind="audio_file",
                    occurred_at="2026-11-08",
                    time_source=untrusted_src,
                    time_trusted=True,
                )
            with self.assertRaises(ValidationError):
                AudioImport(
                    import_id="imp-bad",
                    file_name="rec.m4a",
                    duration_ms=5000,
                    bytes=1024,
                    occurred_at="2026-11-08",
                    time_source=untrusted_src,
                    time_trusted=True,
                )
        with self.assertRaises(ValidationError):
            MeetingTimeUpdate(occurred_at=None, time_trusted=True)

        # AudioImport with file_mtime clue stores clue as time_trusted=False without touching created_at.
        digest_hex = hashlib.sha256(b"synthetic-import-1").hexdigest()
        after_begin = self.wb.begin_import(
            self.agent,
            imp_m["id"],
            AudioImport(
                import_id="imp-clue-1",
                file_name="20261108-copy.m4a",
                duration_ms=12000,
                bytes=4096,
                provider="apple_local",
                audio_digest=digest_hex,
                occurred_at="2026-12-30",
                time_source="file_mtime",
            ),
        )
        self.assertEqual(after_begin["created_at"], orig_created_at)
        self.assertEqual(after_begin["occurred_at"], "2026-12-30")
        self.assertEqual(after_begin["time_source"], "file_mtime")
        self.assertFalse(after_begin["time_trusted"])

        # User confirms actual original date via update_meeting_time -> created_at stays 100% unchanged!
        revised = self.wb.update_meeting_time(
            self.owner,
            imp_m["id"],
            MeetingTimeUpdate(occurred_at="2026-11-08"),
        )
        self.assertEqual(revised["created_at"], orig_created_at)
        self.assertEqual(revised["occurred_at"], "2026-11-08")
        self.assertEqual(revised["time_source"], "user_confirmed")
        self.assertEqual(revised["time_precision"], "day")
        self.assertTrue(revised["time_trusted"])

    def test_m44_m55_untrusted_import_never_overrides_or_conflict_freezes_active_decision(self):
        self.enable_memory()

        # E5 on 2026-11-25 (time_trusted=True): confirmed 3 servers + expansion slot.
        m_e5 = self.create_ended_meeting(
            "星桥容量评审",
            ["因为上次压测没过，星桥生产环境服务器最终改为三台，保留扩容位。"],
            occurred_at="2026-11-25T14:30:00+08:00",
            time_source="session_clock",
            time_trusted=True,
        )
        res_e5 = self.memory.ingest_v11_facts(
            self.owner,
            m_e5,
            [{
                "id": "e5-v1",
                "kind": "decision",
                "modality": "confirmed",
                "initiative": "星桥",
                "subject": "星桥",
                "aspect_key": "服务器数量",
                "scope": "生产环境",
                "value": "三台",
                "numeric_value": 3,
                "unit": "台",
                "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                "reason": "上次压测没过",
                "evidence_ids": [1],
            }],
            known_at="2026-11-25T15:00:00+08:00",
        )
        self.assertEqual(len(res_e5["accepted"]), 1)

        # On 2026-12-30, import an old recording with unknown original date (only file copy date + relative "下周").
        m_untrusted = self.create_ended_meeting(
            "旧录音补导",
            ["星桥生产环境服务器就定两台，下周安排复核。"],
            input_kind="audio_file",
            occurred_at="2026-12-30",
            time_source="file_mtime",
            time_trusted=False,
        )
        pre_confirm_known = "2026-12-30T10:00:00+08:00"
        self.memory.ingest_v11_facts(
            self.owner,
            m_untrusted,
            [{
                "id": "imp-old-v1",
                "kind": "decision",
                "modality": "confirmed",
                "initiative": "星桥",
                "subject": "星桥",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "两台",
                "numeric_value": 2,
                "unit": "台",
                "effective_from": "下周",  # Relative phrase on untrusted date must NOT compute date!
                "changes": [{"relation": "replace", "target": "e5-v1", "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            known_at=pre_confirm_known,
        )

        # Before confirming original date:
        # 1) Active resolution MUST remain "三台" (status='active', NOT 'conflict', NOT '两台'!).
        state_before = self.memory.resolve_issue_state(
            self.owner, "星桥", "equipment_quantity", "production",
            effective_at="2026-12-30",
        )
        self.assertEqual(state_before["status"], "active")
        self.assertIn("三台", state_before["active"]["text"])
        self.assertEqual(len(state_before["history_only"]), 1)
        self.assertEqual(state_before["history_only"][0]["value"], "两台")

        # 2) Global Ask finished cards MUST still return "三台（保留扩容位）" (never frozen by conflict!).
        sid = self.api("POST", "ask/session", {}, 201)["session_id"]
        ask_out = self.api(
            "POST", "ask",
            {"session_id": sid, "turn_id": self.api("POST", "ask", {"session_id": sid, "question": "星桥生产环境服务器现在定几台？"})["turn_id"], "display": True},
        )
        self.assertEqual(ask_out["status"], "answered")
        self.assertIn("三台", ask_out["answer"])
        self.assertIn("保留扩容位", ask_out["answer"])

        # Case A (M55 part 1 + M44): User confirms the imported recording's original date was 2026-11-08 (earlier than E5).
        t_confirm_1 = time.time() + 10
        self.wb.update_meeting_time(
            self.owner,
            m_untrusted,
            MeetingTimeUpdate(occurred_at="2026-11-08", time_source="user_confirmed"),
        )
        # Verify E5 explicitly replacing imp-old-v1 or standing as active when imp-old-v1 was 2026-11-08:
        # Notice imp-old-v1 had effective_from=2026-11-08 < E5 (2026-11-25), so on_meeting_time_updated
        # refuses backward replacement of E5 (2026-11-08 < 2026-11-25)!
        # And historical replay at pre_confirm_known MUST still treat imp-old-v1 as history_only (no future leak!).
        replay_pre = self.memory.resolve_issue_state(
            self.owner, "星桥", "equipment_quantity", "production",
            effective_at="2026-12-30",
            known_at=pre_confirm_known,
        )
        self.assertEqual(replay_pre["status"], "active")
        self.assertEqual(replay_pre["active"]["id"], "e5-v1")
        self.assertEqual(len(replay_pre["history_only"]), 1)

        # Case B (M55 part 2): Import a second untrusted recording with explicit replacement wording,
        # confirm its original date as 2026-12-10 (after E5) -> updates active chain to "两台"!
        m_dec10 = self.create_ended_meeting(
            "十二月容量复议补导",
            ["经预算复议，星桥生产环境服务器从三台正式改回两台。"],
            input_kind="audio_file",
        )
        self.memory.ingest_v11_facts(
            self.owner,
            m_dec10,
            [{
                "id": "dec10-v1",
                "kind": "decision",
                "modality": "confirmed",
                "initiative": "星桥",
                "subject": "星桥",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "两台",
                "numeric_value": 2,
                "unit": "台",
                "changes": [{"relation": "replace", "target": "e5-v1", "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
            known_at="2026-12-30T11:00:00+08:00",
        )
        # Before confirming date on m_dec10, E5 ("三台") is STILL untouched!
        with self.store.read_transaction() as db:
            self.assertNotIn("e5-v1", self.memory._retired_controls(db, self.project))

        # Confirm m_dec10 happened on 2026-12-10 -> now supersedes e5-v1 and settles to "两台"!
        self.wb.update_meeting_time(
            self.owner,
            m_dec10,
            MeetingTimeUpdate(occurred_at="2026-12-10", time_source="user_confirmed"),
        )
        state_after_dec10 = self.memory.resolve_issue_state(
            self.owner, "星桥", "equipment_quantity", "production",
            effective_at="2026-12-30",
        )
        self.assertEqual(state_after_dec10["status"], "active")
        self.assertIn("两台", state_after_dec10["active"]["text"])
        self.assertGreaterEqual(t_confirm_1, 0)


class V31IsolationSlotsJobsAndMigrationTest(MemoryV31Harness):
    """F1, F3, M21, M23, M35, M36, M37, M39, M42, M50."""

    def test_f3_m42_fixed_slots_aspect_normalization_and_dual_layer_isolation(self):
        self.enable_memory()
        mid = self.create_ended_meeting(
            "青杉与星桥技术评审",
            [
                "星桥生产环境服务器最终定为三台，保留扩容位。",
                "青杉低风险订单允许自动审核，仅限低风险订单且单笔不超过50万元。",
            ],
            occurred_at="2026-11-25T10:00:00+08:00",
        )
        out = self.memory.ingest_v11_facts(
            self.owner,
            mid,
            [
                # 1) Free-key `fields` dictionary -> rejected at entry level (F3)
                {
                    "id": "bad-free-fields",
                    "modality": "confirmed",
                    "subject": "星桥",
                    "aspect_key": "server_count",
                    "value": "三台",
                    "fields": {"arbitrary": 3},
                    "evidence_ids": [1],
                },
                # 2) Valid fact with drifting aspect_key ("server_count") + invalid precursor target ->
                #    relation-level isolation strips ONLY bad change relation, normalizes aspect_key, keeps fact!
                {
                    "id": "good-isolated-rel",
                    "modality": "confirmed",
                    "initiative": "星桥",
                    "subject": "星桥",
                    "aspect_key": "server_count",
                    "scope": "生产环境",
                    "value": "三台",
                    "numeric_value": 3,
                    "unit": "台",
                    "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                    "changes": [{"relation": "replace", "target": "nonexistent-precursor-999"}],
                    "evidence_ids": [1],
                },
                # 3) Catalog-echo fake numeric value ("八台" / 8 not in meeting utterance!) -> rejected whole
                {
                    "id": "bad-fake-quote",
                    "modality": "confirmed",
                    "subject": "星桥",
                    "aspect_key": "equipment_quantity",
                    "value": "八台",
                    "numeric_value": 8,
                    "unit": "台",
                    "evidence_ids": [1],
                },
                # 4) Corrupted/ungrounded qualifier ("超过999万元免审") on affirmative claim -> rejected whole!
                {
                    "id": "bad-damaged-qualifier",
                    "modality": "confirmed",
                    "subject": "青杉",
                    "aspect_key": "自动审核",
                    "value": "允许自动审核",
                    "qualifiers": [{"role": "condition", "text": "超过999万元免审", "evidence_ids": [2]}],
                    "evidence_ids": [2],
                },
            ],
        )
        self.assertEqual([f["id"] for f in out["accepted"]], ["good-isolated-rel"])
        saved = out["accepted"][0]
        self.assertEqual(saved["aspect_key"], "equipment_quantity")
        self.assertEqual(saved["changes"], [])
        self.assertEqual(out["diagnostics"]["stripped_relations"], 1)
        self.assertEqual(len(out["diagnostics"]["rejected"]), 3)

        # Verify wb_memory_lookup (including pinyin) never enters wb_business_memory_terms or speech hotwords (§07.5).
        with self.store.read_transaction() as db:
            lookups = self.memory._project_rows(db, _LOOKUP, self.project)
            self.assertTrue(any(row["term_kind"] == "pinyin" for row in lookups))
            active_m = {"project_id": self.project, "id": "live-check", "title": "星桥讨论", "data_scope": "real"}
            hotwords = collect_speech_hotwords(self.wb, db, active_m, limit=40, max_bytes=400)
            for row in lookups:
                if row["term_kind"] == "pinyin":
                    self.assertNotIn(row["norm_key"], hotwords)

    def test_f1_m50_fact_job_four_states_idempotency_and_outcome_unknown_fence(self):
        self.enable_memory(cross_meeting_assist=True)
        m1 = self.create_ended_meeting("星桥立项会", ["星桥生产环境暂定两台服务器。"])
        m2 = self.create_ended_meeting("青杉立项会", ["青杉样机验收须附复核单。"])

        j1 = self.memory.schedule_fact_job(self.owner, m1, explicit=True)
        j2 = self.memory.schedule_fact_job(self.owner, m2, explicit=True)
        self.assertEqual(j1["review_pipeline"], V11_REVIEW_PIPELINE)
        self.assertIsNotNone(j2)

        # Verify zero pollution of wb_business_memory_job!
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory._read(db, _JOB, f"{self.project}:{m1}"))
            self.assertIsNotNone(self.memory._read(db, _FACT_JOB, f"{self.project}:{m1}"))

        # Claim m1 (unsent) and m2 (dispatched), then simulate crash + recover()!
        w1 = self.memory.claim_fact_job(self.agent, self.recipient)
        w2 = self.memory.claim_fact_job(self.agent, self.recipient)
        self.assertEqual({w1["meeting_id"], w2["meeting_id"]}, {m1, m2})
        by_mid = {w1["meeting_id"]: w1, w2["meeting_id"]: w2}
        self.memory.mark_fact_job_dispatched(self.agent, m2, by_mid[m2]["lease"], self.recipient)

        with self.store.transaction() as db:
            self.memory.recover(db)
            rec1 = self.memory._read(db, _FACT_JOB, f"{self.project}:{m1}")
            rec2 = self.memory._read(db, _FACT_JOB, f"{self.project}:{m2}")

        # m1 was unsent -> safely recovered to 'queued'; m2 was dispatched -> fenced as 'outcome_unknown'!
        self.assertEqual(rec1["status"], "queued")
        self.assertEqual(rec1["dispatch_state"], "unsent")
        self.assertEqual(rec2["status"], "failed")
        self.assertEqual(rec2["error"], "outcome_unknown")
        self.assertEqual(rec2["dispatch_state"], "outcome_unknown")

        # Automatic re-schedule on outcome_unknown MUST NOT resend; explicit retry without confirmation fails 409!
        with self.store.transaction() as db:
            m2_doc = self.store._get(db, "wb_meeting", m2)
            still_fenced = self.memory.schedule_fact_job(db, m2_doc, explicit=False)
            self.assertEqual(still_fenced["dispatch_state"], "outcome_unknown")

        # Claim and finish m1; verify duplicate callback is idempotent and does not double-publish!
        w1_retry = self.memory.claim_fact_job(self.agent, self.recipient)
        self.assertEqual(w1_retry["meeting_id"], m1)
        self.memory.mark_fact_job_dispatched(self.agent, m1, w1_retry["lease"], self.recipient)
        payload = {
            "entries": [{
                "kind": "decision",
                "modality": "confirmed",
                "subject": "星桥",
                "aspect_key": "equipment_quantity",
                "scope": "production",
                "value": "两台",
                "numeric_value": 2,
                "unit": "台",
                "evidence_ids": [1],
            }],
        }
        fin1 = self.memory.finish_fact_job(
            self.agent, m1, w1_retry["lease"], self.recipient, raw_payload=payload,
        )
        self.assertEqual(fin1["status"], "done")
        self.assertEqual(fin1["published"], 1)
        fin_dup = self.memory.finish_fact_job(
            self.agent, m1, w1_retry["lease"], self.recipient, raw_payload=payload,
        )
        self.assertEqual(fin_dup["status"], "duplicate_ignored")
        with self.store.read_transaction() as db:
            self.assertEqual(len(self.memory._project_rows(db, _FACT, self.project)), 1)

    def test_m35_m36_m37_dual_read_mixed_corrupted_and_interrupted_batch_migration(self):
        self.enable_memory()
        m_qs = self.create_ended_meeting("青杉验收会", ["青杉样机验收须附复核单。"])
        m_lj = self.create_ended_meeting("蓝鲸日志会", ["蓝鲸归档日志至少保留九十天。"])
        id_qs = self.seed_v10_learned_card(
            m_qs, subject="青杉样机", key="验收", text="青杉样机验收须附复核单。", quality_only=True,
        )
        id_lj = self.seed_v10_learned_card(
            m_lj, subject="蓝鲸归档", key="日志保留", text="蓝鲸归档日志至少保留九十天。", quality_only=True,
        )

        # M35 part 1: Reproduce why naively changing REVIEW_PIPELINE constant to 11 in v10 filter drops 2->0, 1->0:
        with patch("live.business_memory.REVIEW_PIPELINE", 11):
            broken_view = self.memory.settings(self.owner, self.recipient)
            self.assertEqual(len(broken_view["entries"]), 0)
            with self.store.read_transaction() as db:
                self.assertIsNone(self.memory.artifact_selection(db, self.project, self.recipient, "青杉样机验收需要附什么？"))

        # M35 part 2: Actual V3.1 dual-read preserves 2->2 in settings and 1->1 in Ask without mutating v10 or quality_only!
        ok_view = self.memory.settings(self.owner, self.recipient)
        self.assertEqual({e["id"] for e in ok_view["entries"]}, {id_qs, id_lj})
        with self.store.read_transaction() as db:
            sel = self.memory.artifact_selection(db, self.project, self.recipient, "青杉样机验收需要附什么？")
            self.assertEqual([c["id"] for c in sel["cards"]], [id_qs])
            raw_qs = self.memory._read(db, _ENTRY, f"{self.project}:{id_qs}")
            self.assertTrue(raw_qs["quality_only"])
            self.assertEqual(raw_qs["groups"][0]["review_pipeline"], 10)

        # M36: Inject manual, pinned, missing-version, and corrupted records into wb_business_memory_entry.
        manual_card = self.memory.edit(self.owner, {
            "kind": "term",
            "subject": "星桥专名",
            "key": "网关简称",
            "text": "星桥网关内部简称星门。",
            "pinned": True,
        })
        with self.store.transaction() as db:
            self.store._put(db, _ENTRY, f"{self.project}:corrupt-missing-ver", {
                "id": "corrupt-missing-ver", "kind": "unknown_kind", "text": "损坏记录不得升级为已批准",
            })
            self.store._put(db, _ENTRY, f"{self.project}:corrupt-bad-groups", {
                "id": "corrupt-bad-groups", "kind": "rule", "subject": "损坏组",
                "key": "异常", "text": "损坏组记录不得升级为已批准",
                "status": "active", "origin": "learned", "groups": ["not-a-dict"],
            })

        # M37: Run batch migration with batch_size=2 and interrupt after 1 batch;
        # during interruption, exclude m_lj, edit manual_card, and touch file mtime (os.utime);
        # then resume migration and run a second idempotent pass!
        self.server.calls.clear()
        with self.assertRaises(sqlite3.OperationalError):
            self.memory.migrate_v31_batch(self.owner, batch_size=2, interrupt_after_batches=1)

        self.memory.exclude(self.owner, m_lj, True)
        self.memory.edit(
            self.owner,
            {
                "kind": "term",
                "subject": "星桥专名",
                "key": "网关简称",
                "text": "星桥网关内部统称星门二期。",
                "aliases": [],
                "scope": "",
                "effective_on": "2026-11-08",
                "pinned": True,
                "expected_version": manual_card["version"],
            },
            manual_card["id"],
        )
        os.utime(self.db_path, None)

        mig_done = self.memory.migrate_v31_batch(self.owner, batch_size=2)
        self.assertEqual(mig_done["status"], "completed")
        self.assertGreaterEqual(mig_done["isolated_invalid_count"], 2)
        mig_second = self.memory.migrate_v31_batch(self.owner, batch_size=2)
        self.assertEqual(mig_second["status"], "completed")
        self.assertEqual(mig_done["mapped_count"], mig_second["mapped_count"])
        # Zero model requests during migration!
        self.assertEqual(len(self.server.calls), 0)

        with self.store.read_transaction() as db:
            # Excluded m_lj and corrupted entries must NOT appear in antecedent lookup or Ask!
            self.assertIsNone(self.memory._read(db, _LOOKUP, f"{self.project}:v10:{id_lj}"))
            self.assertIsNone(self.memory._read(db, _LOOKUP, f"{self.project}:v10:corrupt-missing-ver"))
            self.assertIsNotNone(self.memory._read(db, _LOOKUP, f"{self.project}:v10:{id_qs}"))
            self.assertIsNotNone(self.memory._read(db, _LOOKUP, f"{self.project}:v10:{manual_card['id']}"))
            ants = self.memory.list_v10_antecedents(db, self.project, artifact=True)
            ant_ids = {a["id"] for a in ants}
            self.assertIn(id_qs, ant_ids)
            self.assertIn(manual_card["id"], ant_ids)
            self.assertNotIn(id_lj, ant_ids)
            self.assertNotIn("corrupt-missing-ver", ant_ids)
            self.assertNotIn("corrupt-bad-groups", ant_ids)

        # M36: settings() continues managing healthy entries without crashing or promoting corrupted rows!
        post_mig_view = self.memory.settings(self.owner, self.recipient)
        ready_ids = {e["id"] for e in post_mig_view["entries"] if e["status"] == "ready"}
        self.assertIn(id_qs, ready_ids)
        self.assertIn(manual_card["id"], ready_ids)
        self.assertNotIn("corrupt-missing-ver", ready_ids)
        self.assertNotIn("corrupt-bad-groups", ready_ids)

    def test_m21_m23_m39_kill_switch_deletion_no_resurrection_and_backup_restore(self):
        self.enable_memory()
        m_e2 = self.create_ended_meeting(
            "星桥十一月初定案",
            ["星桥生产环境服务器就定两台。"],
            occurred_at="2026-11-08T10:00:00+08:00",
        )
        m_forget = self.create_ended_meeting(
            "青杉临时规则",
            ["青杉沙箱调试日志保留七天。"],
            occurred_at="2026-11-09T10:00:00+08:00",
        )
        id_e2 = self.seed_v10_learned_card(
            m_e2, subject="星桥", key="服务器数量", scope="生产环境",
            text="星桥生产环境服务器就定两台。", effective_on="2026-11-08",
        )
        id_fg = self.seed_v10_learned_card(
            m_forget, subject="青杉沙箱", key="日志保留",
            text="青杉沙箱调试日志保留七天。", effective_on="2026-11-09",
        )

        # Take an early backup BEFORE superseding id_e2 and forgetting id_fg (for M39!).
        backup_db = self.root / "pre_change_backup.sqlite3"
        with sqlite3.connect(self.db_path) as src_conn, sqlite3.connect(backup_db) as dst_conn:
            src_conn.backup(dst_conn)

        # Supersede v10 id_e2 with v11 E5 ("三台"), and forget id_fg!
        m_e5 = self.create_ended_meeting(
            "星桥十一月底变更",
            ["星桥生产环境服务器最终改为三台，保留扩容位。"],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        self.memory.ingest_v11_facts(
            self.owner,
            m_e5,
            [{
                "id": "e5-v1",
                "kind": "decision",
                "modality": "confirmed",
                "initiative": "星桥",
                "subject": "星桥",
                "aspect_key": "equipment_quantity",
                "scope": "生产环境",
                "value": "三台",
                "numeric_value": 3,
                "unit": "台",
                "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                "changes": [{"relation": "replace", "target": id_e2, "aspect_key": "equipment_quantity"}],
                "evidence_ids": [1],
            }],
        )
        self.memory.action(self.owner, id_fg, "forget")

        # Answer an Ask question citing e5-v1 before testing M21 deletion & M23 kill-switch.
        sid = self.api("POST", "ask/session", {}, 201)["session_id"]
        shown = self.api(
            "POST", "ask",
            {"session_id": sid, "turn_id": self.api("POST", "ask", {"session_id": sid, "question": "星桥生产环境服务器定几台？"})["turn_id"], "display": True},
        )
        self.assertIn("三台", shown["answer"])

        # M23: Flip emergency kill-switch VERA_MEMORY_EVOLUTION_V2=0, restart stack, verify legacy path
        # never returns retired id_e2 or forgotten id_fg, and emits 0 network calls!
        self.server.calls.clear()
        self._close_v31_stack()
        with patch.dict(os.environ, {MEMORY_EVOLUTION_V2_ENV: "0"}):
            self._open_v31_stack(seed=False)
            self.assertEqual(len(self.server.calls), 0)
            with self.store.read_transaction() as db:
                self.assertIsNone(
                    self.memory.artifact_selection(db, self.project, self.recipient, "星桥生产环境服务器定几台？")
                )
                self.assertIsNone(
                    self.memory.artifact_selection(db, self.project, self.recipient, "青杉沙箱调试日志保留几天？")
                )
            view_off = self.memory.settings(self.owner, self.recipient)
            by_id_off = {e["id"]: e["status"] for e in view_off["entries"]}
            self.assertEqual(by_id_off[id_e2], "superseded")
            self.assertEqual(by_id_off[id_fg], "forgotten")

        # Re-open with VERA_MEMORY_EVOLUTION_V2=1 -> neither id_e2 nor id_fg resurrects; e5-v1 still active.
        self._close_v31_stack()
        self._open_v31_stack(seed=False)
        state_on = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertEqual(state_on["status"], "active")
        self.assertEqual(state_on["active"]["id"], "e5-v1")

        # M21: Delete E5 meeting -> E5 fact text & Ask turn are wiped, and superseded E2 MUST NOT resurrect!
        self.wb.delete_meeting(self.owner, m_e5, m_e5)
        with self.store.read_transaction() as db:
            self.assertEqual(self.memory._project_rows(db, _FACT, self.project), [])
            self.assertIsNone(
                self.memory.artifact_selection(db, self.project, self.recipient, "星桥生产环境服务器定几台？")
            )
        state_after_del = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertNotEqual(state_after_del["status"], "active")
        self.assertIsNone(state_after_del["active"])
        self.assertEqual(self.api("GET", f"ask/session/{sid}")["turns"][0]["status"], "forgotten")

        # M39: Capture post-backup tombstones/retirements, restore old backup mixed with stale recipient &
        # outcome_unknown job, reconcile restrictions first -> forgotten & retired items stay blocked,
        # unknown jobs never auto-send, and unverified forget fence blocks publishing stale state!
        with self.store.read_transaction() as db:
            saved_forgets = list(db.execute("SELECT kind, id, data FROM records WHERE kind=?", (_FORGOTTEN,)))
            saved_controls = list(db.execute("SELECT kind, id, data FROM records WHERE kind=?", (_CONTROL,)))
        self._close_v31_stack()
        shutil.copy2(backup_db, self.db_path)
        self._open_v31_stack(seed=False)
        with self.store.transaction() as db:
            for kind, rid, raw in saved_forgets + saved_controls:
                db.execute("INSERT OR REPLACE INTO records(kind, id, data) VALUES (?, ?, ?)", (kind, rid, raw))
            self.store._put(db, _FACT_JOB, f"{self.project}:m-stale-unknown", {
                "id": f"{self.project}:m-stale-unknown",
                "project_id": self.project,
                "meeting_id": "m-stale-unknown",
                "recipient_id": "0" * 64,
                "status": "running",
                "dispatched": True,
                "dispatch_state": "dispatched",
                "review_pipeline": 11,
            })
        self.server.calls.clear()
        self.memory.reconcile_restored_state(self.owner)
        self.assertEqual(len(self.server.calls), 0)
        restored_view = self.memory.settings(self.owner, self.recipient)
        restored_statuses = {e["id"]: e["status"] for e in restored_view["entries"]}
        self.assertEqual(restored_statuses[id_e2], "superseded")
        self.assertEqual(restored_statuses[id_fg], "forgotten")
        with self.store.read_transaction() as db:
            unknown_job = self.memory._read(db, _FACT_JOB, f"{self.project}:m-stale-unknown")
            self.assertEqual(unknown_job["status"], "failed")
            self.assertEqual(unknown_job["error"], "outcome_unknown")

        # When post-backup forget history cannot be verified, fence refuses publishing stale restored cards!
        self.memory.set_restore_unverified_fence(self.owner, True)
        with self.store.read_transaction() as db:
            self.assertEqual(self.memory.list_v10_antecedents(db, self.project, artifact=True), [])
            self.assertIsNone(self.memory.artifact_selection(db, self.project, self.recipient, "星桥生产环境服务器定几台？"))

    def test_m20_transcript_edit_rebinds_whitespace_only_and_invalidates_number_or_negation_changes(self):
        self.enable_memory()
        m_num = self.create_ended_meeting(
            "星桥容量定案",
            ["星桥生产环境服务器最终改为三台，保留扩容位。"],
            occurred_at="2026-11-25T14:30:00+08:00",
        )
        m_neg = self.create_ended_meeting(
            "青杉压测决定",
            ["不，青杉网关压测改按三轮执行。"],
            occurred_at="2026-11-26T14:30:00+08:00",
        )
        self.memory.ingest_v11_facts(self.owner, m_num, [{
            "id": "m20-num", "kind": "decision", "modality": "confirmed",
            "initiative": "星桥", "subject": "星桥", "aspect_key": "equipment_quantity", "scope": "生产环境",
            "value": "三台", "numeric_value": 3, "unit": "台",
            "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
            "evidence_ids": [1],
        }])
        self.memory.ingest_v11_facts(self.owner, m_neg, [{
            "id": "m20-neg", "kind": "decision", "modality": "confirmed",
            "initiative": "青杉", "subject": "青杉网关", "aspect_key": "压测轮次", "scope": "生产环境",
            "value": "三轮", "numeric_value": 3, "unit": "轮",
            "evidence_ids": [1],
        }])

        # 1) Harmless whitespace edit rebinds cleanly to revision=2 and keeps m20-num active!
        self.wb.correct_transcript(
            self.owner, m_num, "ep1:system-ep1:s1",
            TranscriptCorrection(expected_revision=1, text="  星桥生产环境服务器最终改为三台， 保留扩容位。 "),
        )
        state_rebound = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertEqual(state_rebound["status"], "active")
        with self.store.read_transaction() as db:
            fact_rebound = self.memory._read(db, _FACT, f"{self.project}:m20-num")
            self.assertEqual(fact_rebound["status"], "active")
            self.assertEqual(fact_rebound["evidence"][0]["revision"], 2)

        # 2) Changing number "三台" -> "五台" invalidates m20-num immediately!
        self.wb.correct_transcript(
            self.owner, m_num, "ep1:system-ep1:s1",
            TranscriptCorrection(expected_revision=2, text="星桥生产环境服务器最终改为五台，保留扩容位。"),
        )
        state_num_broken = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertNotEqual(state_num_broken["status"], "active")
        with self.store.read_transaction() as db:
            self.assertEqual(self.memory._read(db, _FACT, f"{self.project}:m20-num")["status"], "disabled")

        # 3) Changing negation punctuation "不，青杉网关压测改按三轮执行。" -> "青杉网关压测不改按三轮执行。" invalidates m20-neg!
        self.wb.correct_transcript(
            self.owner, m_neg, "ep1:system-ep1:s1",
            TranscriptCorrection(expected_revision=1, text="青杉网关压测不改按三轮执行。"),
        )
        state_neg_broken = self.memory.resolve_issue_state(self.owner, "青杉网关", "压测轮次", "生产环境")
        self.assertNotEqual(state_neg_broken["status"], "active")
        with self.store.read_transaction() as db:
            self.assertEqual(self.memory._read(db, _FACT, f"{self.project}:m20-neg")["status"], "disabled")

    def test_m25_m26_m30_m31_lifecycle_issue_isolation_and_sub_scope_contraction(self):
        # M30: Legacy user upgrades without selecting cross_meeting_assist -> legacy v10 jobs run, 0 v11 fact jobs!
        self.enable_memory(cross_meeting_assist=False, learn_future=True)
        m_legacy = self.create_ended_meeting("旧范围延续会", ["星桥生产环境服务器就定两台。"], occurred_at="2026-11-08T10:00:00+08:00")
        with self.store.read_transaction() as db:
            self.assertIsNotNone(self.memory._read(db, _JOB, f"{self.project}:{m_legacy}"))
            self.assertIsNone(self.memory._read(db, _FACT_JOB, f"{self.project}:{m_legacy}"))

        id_v10 = self.seed_v10_learned_card(
            m_legacy, subject="星桥", key="服务器数量", scope="生产环境",
            text="星桥生产环境服务器就定两台。", effective_on="2026-11-08",
        )

        # User enables unified cross_meeting_assist once (F7 / §09.1).
        self.enable_memory(cross_meeting_assist=True)

        # M31: Sub-capability contraction: disable context_directory -> claim_fact_job sends context=None!
        self.memory.configure(
            self.owner, self.recipient, True,
            realtime=True, history=True, artifact_contract=1,
            cross_meeting_assist=True,
            assist_scopes={"context_directory": False, "post_meeting": True},
        )
        m_no_dir = self.create_ended_meeting("禁目录提炼会", ["星桥生产环境服务器改为三台。"], occurred_at="2026-11-25T10:00:00+08:00")
        claimed_no_dir = self.memory.claim_fact_job(self.agent, self.recipient)
        self.assertEqual(claimed_no_dir["meeting_id"], m_no_dir)
        self.assertIsNone(claimed_no_dir["context"])

        # Re-enable full cross_meeting_assist and verify M25/M26 suspend -> resume -> revoke (no fallback to two!).
        self.memory.configure(
            self.owner, self.recipient, True,
            realtime=True, history=True, artifact_contract=1,
            cross_meeting_assist=True,
            assist_scopes={"context_directory": True, "post_meeting": True},
        )
        self.memory.ingest_v11_facts(self.owner, m_no_dir, [{
            "id": "cap-3", "kind": "decision", "modality": "confirmed",
            "initiative": "星桥", "subject": "星桥", "aspect_key": "equipment_quantity", "scope": "生产环境",
            "value": "三台", "numeric_value": 3, "unit": "台",
            "changes": [{"relation": "replace", "target": id_v10}],
            "evidence_ids": [1],
        }])
        with self.store.read_transaction() as db:
            # Verify wb_memory_issue NEVER exposes a shared global current_value (§10.1).
            for issue_doc in self.memory._project_rows(db, _ISSUE, self.project):
                self.assertNotIn("current_value", issue_doc)

        m_susp = self.create_ended_meeting("采购暂缓会", ["星桥生产环境三台服务器采购决定暂时挂起暂停执行。"], occurred_at="2026-11-27T10:00:00+08:00")
        self.memory.ingest_v11_facts(self.owner, m_susp, [{
            "id": "cap-susp", "kind": "decision", "modality": "confirmed",
            "initiative": "星桥", "subject": "星桥", "aspect_key": "equipment_quantity", "scope": "生产环境",
            "value": "暂停三台采购",
            "changes": [{"relation": "suspend", "target": "cap-3"}],
            "evidence_ids": [1],
        }])
        self.assertEqual(
            self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")["status"],
            "suspended",
        )
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.project, self.recipient, "星桥生产环境服务器数量要求是什么？"))

        m_res = self.create_ended_meeting("采购恢复会", ["星桥生产环境压测达标，正式恢复之前暂停的三台服务器方案。"], occurred_at="2026-11-29T10:00:00+08:00")
        self.memory.ingest_v11_facts(self.owner, m_res, [{
            "id": "cap-res", "kind": "decision", "modality": "confirmed",
            "initiative": "星桥", "subject": "星桥", "aspect_key": "equipment_quantity", "scope": "生产环境",
            "value": "恢复三台服务器",
            "changes": [{"relation": "resume", "target": "cap-3"}],
            "evidence_ids": [1],
        }])
        resumed = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertEqual(resumed["status"], "active")
        self.assertIn("三台", resumed["active"]["text"])

        m_rev = self.create_ended_meeting("采购取消会", ["星桥生产环境三台服务器方案正式作废取消。"], occurred_at="2026-12-02T10:00:00+08:00")
        self.memory.ingest_v11_facts(self.owner, m_rev, [{
            "id": "cap-rev", "kind": "decision", "modality": "confirmed",
            "initiative": "星桥", "subject": "星桥", "aspect_key": "equipment_quantity", "scope": "生产环境",
            "value": "三台方案作废",
            "changes": [{"relation": "revoke", "target": "cap-3"}],
            "evidence_ids": [1],
        }])
        revoked = self.memory.resolve_issue_state(self.owner, "星桥", "equipment_quantity", "生产环境")
        self.assertEqual(revoked["status"], "revoked")
        self.assertIsNone(revoked["active"])
        with self.store.read_transaction() as db:
            # Must NOT fall back to older two-server v10 card!
            self.assertIsNone(self.memory.artifact_selection(db, self.project, self.recipient, "星桥生产环境服务器数量要求是什么？"))

        # M28: Inject mutual cycle b1 <-> b2 directly into wb_memory_fact -> must reject both cyclic edges and return conflict!
        m_cyc1 = self.create_ended_meeting("蓝鲸并发分支一", ["蓝鲸生产环境连接池上限改为三百。"], occurred_at="2026-12-03T10:00:00+08:00")
        m_cyc2 = self.create_ended_meeting("蓝鲸并发分支二", ["蓝鲸生产环境连接池上限改为四百。"], occurred_at="2026-12-03T10:05:00+08:00")
        self.memory.ingest_v11_facts(self.owner, m_cyc1, [{
            "id": "cyc-b1", "kind": "decision", "modality": "confirmed",
            "initiative": "蓝鲸", "subject": "蓝鲸", "aspect_key": "连接池上限", "scope": "生产环境",
            "value": "三百", "numeric_value": 300,
            "evidence_ids": [1],
        }])
        self.memory.ingest_v11_facts(self.owner, m_cyc2, [{
            "id": "cyc-b2", "kind": "decision", "modality": "confirmed",
            "initiative": "蓝鲸", "subject": "蓝鲸", "aspect_key": "连接池上限", "scope": "生产环境",
            "value": "四百", "numeric_value": 400,
            "changes": [{"relation": "replace", "target": "cyc-b1"}],
            "evidence_ids": [1],
        }])
        with self.store.transaction() as db:
            b1_doc = self.memory._read(db, _FACT, f"{self.project}:cyc-b1")
            b1_doc["changes"] = [{"relation": "replace", "target": "cyc-b2", "target_gen": "v11", "aspect_key": b1_doc["aspect_key"]}]
            self.store._put(db, _FACT, f"{self.project}:cyc-b1", b1_doc)
        cyc_state = self.memory.resolve_issue_state(self.owner, "蓝鲸", "连接池上限", "生产环境")
        self.assertEqual(cyc_state["status"], "conflict")
        self.assertIsNone(cyc_state["active"])


class RealBuild93CrossVersionTakeoverTest(unittest.TestCase):
    """M38: Real build 93 (wt/formal-build93) -> V3.1 -> Real build 93 (recover + _scan_history_page) -> V3.1."""

    def _run_formal_build93_script(self, script_code, payload_in):
        """Execute actual wt/formal-build93 Python code in a clean subprocess exchanging JSON via temp files."""
        b93_bm = FORMAL_BUILD93_ROOT / "live" / "business_memory.py"
        if not b93_bm.is_file() and os.environ.get("CI", "").lower() in {"1", "true", "yes"}:
            self.skipTest(f"formal-build93 worktree checkout not mounted in cloud CI runner: {FORMAL_BUILD93_ROOT}")
        self.assertTrue(
            b93_bm.is_file(),
            f"Missing formal-build93 checkout at {FORMAL_BUILD93_ROOT}",
        )
        in_path = self.root / "b93_in.json"
        out_path = self.root / "b93_out.json"
        script_path = self.root / "b93_step.py"
        in_path.write_text(json.dumps(payload_in, ensure_ascii=False), encoding="utf-8")
        if out_path.exists():
            out_path.unlink()
        script_path.write_text(textwrap.dedent(script_code), encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if k != MEMORY_EVOLUTION_V2_ENV}
        env.update({
            "PYTHONPATH": str(FORMAL_BUILD93_ROOT),
            "ZSJH_LIVE_MODEL_ENDPOINT": payload_in["base_url"],
            "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
            "ZSJH_LIVE_MODEL_NAME": "synth-b93",
            "ZSJH_LIVE_MODEL_API_KEY": "fixture-key",
            "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
            "ZSJH_WB_MODEL_APPROVED": "true",
            "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
        })
        proc = subprocess.run(
            [sys.executable, str(script_path), str(in_path), str(out_path)],
            cwd=str(FORMAL_BUILD93_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(
            proc.returncode, 0,
            f"formal-build93 subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertTrue(out_path.is_file(), "formal-build93 subprocess did not write output JSON file")
        return json.loads(out_path.read_text(encoding="utf-8"))

    def test_m38_closed_loop_build93_to_v31_to_real_build93_to_v31_and_ask_top3(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        if True:
            self.root = Path(tmp_dir.name)
            db_path = self.root / "shared_m38.sqlite3"
            meetings_dir = self.root / "meetings"
            providers_path = self.root / "providers.json"

            server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), ask_fixture.CaptureModel)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            server.calls = []
            server.payloads = []
            server.on_call = lambda prompt: {"card_ids": list(range(1, len(prompt.get("cards", ())) + 1))}
            Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            base_url = f"http://127.0.0.1:{server.server_port}"

            # --------------------------------------------------------------
            # STEP 1: Real build 93 creates the SQLite DB, learns v10 cards,
            # and includes an owner-edited (origin="corrected") v10 card.
            # --------------------------------------------------------------
            step1_out = self._run_formal_build93_script(
                """
                import json, sys, time
                from pathlib import Path
                from live.store import LiveStore
                from live.workbench import Workbench
                from live.workbench_contracts import AudioEvent, MeetingPermissions, NewMeeting
                from live.provider_settings import ModelService, ProviderSettings, SearchService, Services
                from live.meeting_ask import MeetingAsk
                from live.workbench_runtime import TextModel, WorkbenchRuntime

                cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
                store = LiveStore(Path(cfg["db_path"]))
                store.seed(title="跨版本实测域", fixture=True)
                owner = store.authenticate("fixture-owner-0")
                agent = store.authenticate("fixture-agent-3")
                wb = Workbench(store, Path(cfg["meetings_dir"]), {"model_enabled": True, "memory_learning_quality_trial": True})
                ps = ProviderSettings(Path(cfg["providers_path"]))
                ps.commit(Services(
                    revision=1,
                    model=ModelService(name="synth-b93", base_url=cfg["base_url"]),
                    search=SearchService(),
                ))
                wb.provider_settings = ps
                wb.meeting_ask = MeetingAsk(wb, ps)
                wb.meeting_ask.sync_recipient()
                rid = wb.meeting_ask.current_recipient()["recipient_id"]

                def make_meeting(title, line):
                    m = wb.create(owner, NewMeeting(title=title, permissions=MeetingPermissions(model=True, auto_summary=False)))
                    mid = m["id"]
                    wb.audio(agent, mid, AudioEvent(
                        meeting_id=mid, capture_epoch="e1", stream_id="system-e1", seq=1,
                        type="transcript.final", source="system", occurred_at="2026-11-08T09:00:00Z",
                        segment_id="s1", revision=1, audio_start_ms=1000, audio_end_ms=2000, text=line,
                    ))
                    wb.control(owner, mid, "end")
                    with store.transaction() as db:
                        doc = store._get(db, "wb_meeting", mid)
                        if doc.get("summary"):
                            doc["summary"]["state"] = "local_only"
                            store._put(db, "wb_meeting", mid, doc)
                    return mid

                m_cap = make_meeting("星桥容量初版", "星桥生产环境服务器就定两台。")
                m_revoke = make_meeting("星桥备份旧规", "星桥冷备磁带每月异地封存一次。")
                m_curated = make_meeting("星桥演练规定", "星桥灾备切换演练每半年执行一次。")

                wb.business_memory.configure(owner, rid, True, realtime=True, history=True, artifact_contract=1)
                wb.business_memory.backfill(owner, rid, [m_cap, m_revoke, m_curated])

                class LocalStub(TextModel):
                    def __init__(self):
                        self.config = ps.current.model
                    def close(self):
                        pass
                    def call(self, system, content, *, before_request=None, before_dispatch=None, **_kw):
                        if before_request: before_request()
                        if before_dispatch: before_dispatch()
                        txt = json.dumps(content, ensure_ascii=False)
                        if "两台" in txt:
                            return {"entries": [{"kind": "rule", "subject": "星桥", "key": "服务器数量", "scope": "生产环境",
                                                 "text": "星桥生产环境服务器就定两台。", "evidence_ids": [1]}]}
                        if "冷备磁带" in txt:
                            return {"entries": [{"kind": "rule", "subject": "星桥", "key": "冷备归档", "scope": "生产环境",
                                                 "text": "星桥冷备磁带每月异地封存一次。", "evidence_ids": [1]}]}
                        return {"entries": [{"kind": "rule", "subject": "星桥", "key": "灾备演练", "scope": "生产环境",
                                             "text": "星桥灾备切换演练每半年执行一次。", "evidence_ids": [1]}]}

                stub = LocalStub()
                rt = WorkbenchRuntime(wb, model=stub)
                wb.runtime = rt
                while True:
                    w = wb.business_memory.claim(agent, rid)
                    if not w:
                        break
                    rt._learn(agent, w, stub)

                entries = wb.business_memory.settings(owner, rid)["entries"]
                by_key = {e["key"]: e for e in entries}
                cur = by_key["灾备演练"]
                edited = wb.business_memory.edit(owner, {
                    "kind": cur["kind"], "subject": cur["subject"], "key": cur["key"], "scope": cur["scope"],
                    "text": "星桥灾备切换演练每季度执行一次（人工精调确认版）。",
                    "aliases": cur["aliases"], "effective_on": cur["effective_on"], "pinned": True,
                    "expected_version": cur["version"],
                }, cur["id"])

                rt.close()
                wb.meeting_ask.close()
                store.close()
                Path(sys.argv[2]).write_text(json.dumps({
                    "project": owner["project_id"],
                    "recipient": rid,
                    "m_cap": m_cap,
                    "m_revoke": m_revoke,
                    "m_curated": m_curated,
                    "id_cap": by_key["服务器数量"]["id"],
                    "id_revoke": by_key["冷备归档"]["id"],
                    "id_curated": edited["id"],
                    "curated_origin": edited["origin"],
                }, ensure_ascii=False), encoding="utf-8")
                """,
                {
                    "db_path": str(db_path),
                    "meetings_dir": str(meetings_dir),
                    "providers_path": str(providers_path),
                    "base_url": base_url,
                },
            )
            self.assertEqual(step1_out["curated_origin"], "corrected")

            # --------------------------------------------------------------
            # STEP 2: V3.1 opens the build-93 DB:
            # - replaces v10 `id_cap` ("两台") with v11 `e5-v1` ("三台 + 保留扩容位")
            # - revokes v10 `id_revoke` ("冷备磁带") via v11 `revoke`
            # - ingests automatic v11 trying to override `id_curated` -> MUST protect manual/corrected v10!
            # - adds 2 extra independent 星桥 v11 decisions + 1 oversized (>400 chars) v11 decision
            # - creates a v11 meeting to be deleted inside build 93 during downgrade
            # - leaves a running `wb_memory_fact_job` (`review_pipeline=11`) in SQLite!
            # --------------------------------------------------------------
            store_v31 = LiveStore(db_path)
            owner = store_v31.authenticate("fixture-owner-0")
            agent = store_v31.authenticate("fixture-agent-3")
            wb_v31 = Workbench(store_v31, meetings_dir, {"model_enabled": True, "memory_learning_quality_trial": True})
            ps_v31 = ProviderSettings(providers_path)
            wb_v31.provider_settings = ps_v31
            wb_v31.meeting_ask = MeetingAsk(wb_v31, ps_v31)
            wb_v31.meeting_ask.sync_recipient()
            rid = step1_out["recipient"]
            wb_v31.business_memory.configure(
                owner, rid, True, realtime=True, history=True, artifact_contract=1, cross_meeting_assist=True,
            )

            def add_v31_meeting(title, line, occ="2026-11-25T14:30:00+08:00"):
                m = wb_v31.create(owner, NewMeeting(
                    title=title, occurred_at=occ, time_source="session_clock", time_trusted=True,
                    permissions=MeetingPermissions(model=True, auto_summary=False),
                ))
                mid = m["id"]
                wb_v31.audio(agent, mid, AudioEvent(
                    meeting_id=mid, capture_epoch="e1", stream_id="system-e1", seq=1,
                    type="transcript.final", source="system", occurred_at=occ,
                    segment_id="s1", revision=1, audio_start_ms=1000, audio_end_ms=2000, text=line,
                ))
                wb_v31.control(owner, mid, "end")
                return mid

            m_e5 = add_v31_meeting("星桥容量变更会", "星桥生产环境服务器最终改为三台，保留扩容位。")
            m_rev_act = add_v31_meeting("星桥备份裁撤会", "星桥生产环境冷备磁带异地封存方案正式作废取消。")
            m_auto_drill = add_v31_meeting("星桥演练讨论", "星桥生产环境灾备演练按每年一次执行。")
            m_perf = add_v31_meeting("星桥压测标准会", "星桥生产环境网关压测阈值不低于500并发。")
            m_rto = add_v31_meeting("星桥恢复指标会", "星桥生产环境故障恢复目标定为15分钟内完成。")
            long_cond = "须同时满足跨可用区双活心跳核验通过且完成全链路回放签字确认及安全审计备案" * 12
            m_over = add_v31_meeting("星桥超长条款会", f"星桥生产环境灰度放行规则：{long_cond}。")
            m_to_del_in_b93 = add_v31_meeting("待旧版删除会议", "星桥临时测试节点定为一台。")
            m_job_running = add_v31_meeting("运行中v11任务会议", "星桥监控告警采样间隔定为10秒。")

            wb_v31.business_memory.ingest_v11_facts(owner, m_e5, [{
                "id": "v11-e5-cap", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "服务器数量", "scope": "生产环境",
                "value": "三台", "numeric_value": 3, "unit": "台",
                "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                "changes": [{"relation": "replace", "target": step1_out["id_cap"]}],
                "evidence_ids": [1],
            }])
            wb_v31.business_memory.ingest_v11_facts(owner, m_rev_act, [{
                "id": "v11-revoke-tape", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "冷备归档", "scope": "生产环境",
                "value": "冷备磁带方案已作废",
                "changes": [{"relation": "revoke", "target": step1_out["id_revoke"]}],
                "evidence_ids": [1],
            }])
            drill_out = wb_v31.business_memory.ingest_v11_facts(owner, m_auto_drill, [{
                "id": "v11-auto-drill", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "灾备演练", "scope": "生产环境",
                "value": "每年执行一次",
                "changes": [{"relation": "replace", "target": step1_out["id_curated"]}],
                "evidence_ids": [1],
            }])
            self.assertEqual(drill_out["diagnostics"]["protected_manual_v10"], 1)

            wb_v31.business_memory.ingest_v11_facts(owner, m_perf, [{
                "id": "v11-perf-500", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "压测并发阈值", "scope": "生产环境",
                "value": "压测阈值不低于500并发", "numeric_value": 500,
                "evidence_ids": [1],
            }])
            wb_v31.business_memory.ingest_v11_facts(owner, m_rto, [{
                "id": "v11-rto-15m", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "故障恢复目标", "scope": "生产环境",
                "value": "故障恢复目标定为15分钟内完成", "numeric_value": 15, "unit": "分钟",
                "evidence_ids": [1],
            }])
            wb_v31.business_memory.ingest_v11_facts(owner, m_over, [{
                "id": "v11-oversized", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "灰度放行规则", "scope": "生产环境",
                "value": "允许灰度放行",
                "qualifiers": [{"role": "condition", "text": long_cond[:230], "evidence_ids": [1]},
                               {"role": "condition", "text": long_cond[:220] + "补充核验", "evidence_ids": [1]}],
                "evidence_ids": [1],
            }])
            wb_v31.business_memory.ingest_v11_facts(owner, m_to_del_in_b93, [{
                "id": "v11-del-target", "kind": "decision", "modality": "confirmed",
                "initiative": "星桥", "subject": "星桥", "aspect_key": "临时节点", "scope": "测试环境",
                "value": "临时测试节点定为一台",
                "evidence_ids": [1],
            }])
            m_qs_v11 = add_v31_meeting("青杉限流定案", "青杉网关限流阈值定为每秒一千次。")
            wb_v31.business_memory.ingest_v11_facts(owner, m_qs_v11, [{
                "id": "v11-qs-rate", "kind": "decision", "modality": "confirmed",
                "initiative": "青杉", "subject": "青杉网关", "aspect_key": "限流阈值", "scope": "生产环境",
                "value": "限流阈值定为每秒一千次",
                "evidence_ids": [1],
            }])

            # Verify stored v10 statuses strictly obey V10_ALLOWED_STORED_STATUSES!
            with store_v31.read_transaction() as db:
                for row in wb_v31.business_memory._project_rows(db, _ENTRY, owner["project_id"]):
                    self.assertIn(row["status"], V10_ALLOWED_STORED_STATUSES)

            wb_v31.business_memory.schedule_fact_job(owner, m_job_running, explicit=True)
            claimed_job = wb_v31.business_memory.claim_fact_job(agent, rid)
            self.assertEqual(claimed_job["meeting_id"], m_job_running)

            wb_v31.meeting_ask.close()
            store_v31.close()

            # --------------------------------------------------------------
            # STEP 3: REAL build 93 (`wt/formal-build93`) opens the V3.1 DB!
            # - Runs `recover()`
            # - Runs `_scan_history_page()` AND explicit `backfill` relearn on `m_cap` & `m_revoke`
            # - Queries `settings()` & `artifact_selection()`
            # - Deletes `m_to_del_in_b93`
            # --------------------------------------------------------------
            step3_out = self._run_formal_build93_script(
                """
                import json, sys
                from pathlib import Path
                from live.store import LiveStore
                from live.workbench import Workbench
                from live.provider_settings import ModelService, ProviderSettings
                from live.meeting_ask import MeetingAsk
                from live.workbench_runtime import TextModel, WorkbenchRuntime

                cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
                store = LiveStore(Path(cfg["db_path"]))
                owner = store.authenticate("fixture-owner-0")
                agent = store.authenticate("fixture-agent-3")
                proj = owner["project_id"]
                wb = Workbench(store, Path(cfg["meetings_dir"]), {"model_enabled": True, "memory_learning_quality_trial": True})
                ps = ProviderSettings(Path(cfg["providers_path"]))
                wb.provider_settings = ps
                wb.meeting_ask = MeetingAsk(wb, ps)
                wb.meeting_ask.sync_recipient()
                rid = cfg["recipient"]

                # 1) Real build 93 recover(): must NOT touch, mis-upgrade, or fail wb_memory_fact_job!
                with store.transaction() as db:
                    wb.business_memory.recover(db)
                    fact_job_after_recover = json.loads(
                        db.execute("SELECT data FROM records WHERE kind='wb_memory_fact_job' AND id=?",
                                   (f"{proj}:{cfg['m_job_running']}",)).fetchone()[0]
                    )

                # 2) Trigger _scan_history_page() AND explicit backfill relearn on m_cap & m_revoke!
                wb.business_memory.configure(
                    owner, rid, True, realtime=True, history=True,
                    learn_completed=True, learn_future=True, artifact_contract=1,
                )
                with store.transaction() as db:
                    bm_cfg = wb.business_memory._config(db, proj)
                    wb.business_memory._scan_history_page(db, proj, bm_cfg)
                wb.business_memory.backfill(owner, rid, [cfg["m_cap"], cfg["m_revoke"]])

                class RelearnAttemptStub(TextModel):
                    def __init__(self):
                        self.config = ps.current.model
                    def close(self):
                        pass
                    def call(self, system, content, *, before_request=None, before_dispatch=None, **_kw):
                        if before_request: before_request()
                        if before_dispatch: before_dispatch()
                        txt = json.dumps(content, ensure_ascii=False)
                        if "两台" in txt:
                            return {"entries": [{"kind": "rule", "subject": "星桥", "key": "服务器数量", "scope": "生产环境",
                                                 "text": "星桥生产环境服务器就定两台。", "evidence_ids": [1]}]}
                        if "冷备磁带" in txt:
                            return {"entries": [{"kind": "rule", "subject": "星桥", "key": "冷备归档", "scope": "生产环境",
                                                 "text": "星桥冷备磁带每月异地封存一次。", "evidence_ids": [1]}]}
                        return {"entries": []}

                stub = RelearnAttemptStub()
                rt = WorkbenchRuntime(wb, model=stub)
                wb.runtime = rt
                for _ in range(20):
                    w = wb.business_memory.claim(agent, rid)
                    if not w:
                        break
                    rt._learn(agent, w, stub)

                # 3) Inspect build 93 view & artifact_selection: retired v10 cards MUST NOT resurrect!
                view = wb.business_memory.settings(owner, rid)
                ready_texts = [e["text"] for e in view["entries"] if e["status"] == "ready"]
                with store.read_transaction() as db:
                    sel_cap = wb.business_memory.artifact_selection(db, proj, rid, "星桥生产环境服务器数量定几台？")
                    sel_tape = wb.business_memory.artifact_selection(db, proj, rid, "星桥生产环境冷备磁带怎么封存？")
                    sel_cur = wb.business_memory.artifact_selection(db, proj, rid, "星桥生产环境灾备演练多久一次？")

                # 4) Create a brand-new meeting in build 93 producing a conflicting v10 card on 青杉网关 限流阈值 (§11.3)!
                from live.workbench_contracts import AudioEvent, MeetingPermissions, NewMeeting
                m_b93_new = wb.create(owner, NewMeeting(
                    title="降级期青杉新会",
                    permissions=MeetingPermissions(model=True, auto_summary=False),
                ))["id"]
                wb.audio(agent, m_b93_new, AudioEvent(
                    meeting_id=m_b93_new, capture_epoch="e1", stream_id="system-e1", seq=1,
                    type="transcript.final", source="system", occurred_at="2026-12-01T09:00:00Z",
                    segment_id="s1", revision=1, audio_start_ms=1000, audio_end_ms=2000,
                    text="青杉网关生产环境限流阈值调整为每秒两千次。",
                ))
                wb.control(owner, m_b93_new, "end")
                with store.transaction() as db:
                    doc_new = store._get(db, "wb_meeting", m_b93_new)
                    if doc_new.get("summary"):
                        doc_new["summary"]["state"] = "local_only"
                        store._put(db, "wb_meeting", m_b93_new, doc_new)
                    j_new = wb.business_memory._read(db, "wb_business_memory_job", f"{proj}:{m_b93_new}")
                    if j_new:
                        j_new["after"] = 0
                        store._put(db, "wb_business_memory_job", f"{proj}:{m_b93_new}", j_new)

                class DowngradeNewStub(TextModel):
                    def __init__(self):
                        self.config = ps.current.model
                    def close(self):
                        pass
                    def call(self, system, content, *, before_request=None, before_dispatch=None, **_kw):
                        if before_request: before_request()
                        if before_dispatch: before_dispatch()
                        return {"entries": [{"kind": "rule", "subject": "青杉网关", "key": "限流阈值", "scope": "生产环境",
                                             "text": "青杉网关生产环境限流阈值调整为每秒两千次。", "evidence_ids": [1]}]}

                new_stub = DowngradeNewStub()
                while True:
                    w = wb.business_memory.claim(agent, rid)
                    if not w:
                        break
                    rt._learn(agent, w, new_stub)

                # 5) Delete m_to_del_in_b93 inside real build 93 -> additive SQLite trigger must purge v11 fact!
                wb.delete_meeting(owner, cfg["m_to_del_in_b93"], cfg["m_to_del_in_b93"])
                with store.read_transaction() as db:
                    rem_del_fact = db.execute(
                        "SELECT count(*) FROM records WHERE kind='wb_memory_fact' AND id=?",
                        (f"{proj}:v11-del-target",),
                    ).fetchone()[0]
                    total_v11_facts = db.execute(
                        "SELECT count(*) FROM records WHERE kind='wb_memory_fact'",
                    ).fetchone()[0]

                rt.close()
                wb.meeting_ask.close()
                store.close()
                Path(sys.argv[2]).write_text(json.dumps({
                    "fact_job_after_recover": fact_job_after_recover,
                    "ready_texts": ready_texts,
                    "sel_cap": sel_cap,
                    "sel_tape": sel_tape,
                    "sel_cur_ids": [c["id"] for c in (sel_cur or {}).get("cards", [])],
                    "rem_del_fact": rem_del_fact,
                    "total_v11_facts": total_v11_facts,
                }, ensure_ascii=False), encoding="utf-8")
                """,
                {
                    "db_path": str(db_path),
                    "meetings_dir": str(meetings_dir),
                    "providers_path": str(providers_path),
                    "base_url": base_url,
                    "recipient": rid,
                    "m_cap": step1_out["m_cap"],
                    "m_revoke": step1_out["m_revoke"],
                    "m_to_del_in_b93": m_to_del_in_b93,
                    "m_job_running": m_job_running,
                },
            )

            # Verify F1: build 93 recover() left wb_memory_fact_job 100% untouched (status='running', review_pipeline=11)!
            self.assertEqual(step3_out["fact_job_after_recover"]["status"], "running")
            self.assertEqual(step3_out["fact_job_after_recover"]["review_pipeline"], 11)
            # Verify F2 / M38: neither _scan_history_page() nor backfill relearn could resurrect "两台" or "冷备磁带"!
            for ready_t in step3_out["ready_texts"]:
                self.assertNotIn("就定两台", ready_t)
                self.assertNotIn("冷备磁带每月", ready_t)
            cap_card_ids = [c["id"] for c in (step3_out["sel_cap"] or {}).get("cards", [])]
            tape_card_ids = [c["id"] for c in (step3_out["sel_tape"] or {}).get("cards", [])]
            self.assertNotIn(step1_out["id_cap"], cap_card_ids)
            self.assertNotIn(step1_out["id_revoke"], cap_card_ids)
            self.assertNotIn(step1_out["id_cap"], tape_card_ids)
            self.assertNotIn(step1_out["id_revoke"], tape_card_ids)
            self.assertEqual(step3_out["sel_cur_ids"], [step1_out["id_curated"]])
            # Verify downgrade deletion trigger purged v11-del-target while preserving remaining v11 facts!
            self.assertEqual(step3_out["rem_del_fact"], 0)
            self.assertGreaterEqual(step3_out["total_v11_facts"], 5)

            # --------------------------------------------------------------
            # STEP 4: Re-open in V3.1 and verify unified Ask Top-3 settlement
            # and manual/corrected v10 protection over automatic v11!
            # --------------------------------------------------------------
            with patch.dict(
                os.environ,
                {
                    "ZSJH_LIVE_MODEL_ENDPOINT": base_url,
                    "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                    "ZSJH_LIVE_MODEL_NAME": "synth-b93",
                    "ZSJH_LIVE_MODEL_API_KEY": "fixture-key",
                    "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                    "ZSJH_WB_MODEL_APPROVED": "true",
                    "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                },
            ):
                app_back = create_app(
                    db_path,
                    {
                        "TESTING": True,
                        "WORKBENCH_ROOT": meetings_dir,
                        "WORKBENCH_SETTINGS_PATH": providers_path,
                        "WORKBENCH_CAPABILITIES": {"memory_learning_quality_trial": True},
                    },
                )
                wb_back = app_back.extensions["workbench"]
                store_back = wb_back.store
                self.addCleanup(store_back.close)
                self.addCleanup(wb_back.meeting_ask.close)
                owner_back = store_back.authenticate("fixture-owner-0")
                rt_back = WorkbenchRuntime.configured(wb_back)
                self.addCleanup(rt_back.close)

                with store_back.transaction() as db:
                    wb_back.business_memory.recover(db)
                    fj_recovered = wb_back.business_memory._read(db, _FACT_JOB, f"{owner_back['project_id']}:{m_job_running}")
                    # Unsent running v11 job safely recovered to queued on V3.1 reopen!
                    self.assertEqual(fj_recovered["status"], "queued")

                # Global Ask query matching 星桥生产环境 across 4+ settled slots + 1 revoked slot + 1 oversized slot:
                # 1) Must settle v10+v11 first (old "两台" & revoked "冷备磁带" absent; oversized >400-char skipped whole)
                # 2) Curated v10 ("人工精调确认版") MUST beat automatic v11 ("每年执行一次")!
                # 3) Must cap wire cards at <= 3!
                server.calls.clear()
                client = app_back.test_client()
                headers = {"Authorization": "Bearer fixture-owner-0"}
                sid = client.post("/live/v2/ask/session", headers=headers, json={}).get_json()["session_id"]
                r1 = client.post(
                    "/live/v2/ask",
                    headers=headers,
                    json={"session_id": sid, "question": "星桥生产环境目前服务器数量、灾备演练、压测与恢复有什么要求？"},
                )
                self.assertEqual(r1.status_code, 200, r1.get_json())
                r_show = client.post(
                    "/live/v2/ask",
                    headers=headers,
                    json={"session_id": sid, "turn_id": r1.get_json()["turn_id"], "display": True},
                )
                self.assertEqual(r_show.status_code, 200, r_show.get_json())
                shown = r_show.get_json()
                self.assertEqual(shown["status"], "answered")
                self.assertEqual(len(server.calls), 1)
                sent_cards = server.calls[0]["cards"]
                self.assertLessEqual(len(sent_cards), 3)
                self.assertEqual(len(sent_cards), 3)
                wire_rules = "\n".join(c["rule"] for c in sent_cards)
                self.assertIn("人工精调确认版", wire_rules)
                self.assertNotIn("每年执行一次", wire_rules)
                self.assertNotIn("就定两台", wire_rules)
                self.assertNotIn("冷备磁带", wire_rules)
                self.assertNotIn("灰度放行", wire_rules)

                # Verify conflict created by build 93 new meeting during downgrade is detected on V3.1 reopen (§11.3)!
                qs_conflict = wb_back.business_memory.resolve_issue_state(
                    owner_back, "青杉网关", "限流阈值", "生产环境", artifact=True,
                )
                self.assertEqual(qs_conflict["status"], "conflict")
                with store_back.read_transaction() as db:
                    self.assertIsNone(
                        wb_back.business_memory.artifact_selection(
                            db, owner_back["project_id"], rid, "青杉网关生产环境限流阈值是多少？",
                        )
                    )

    def test_v31_cascade_delete_preserves_surviving_issues_and_tombstones_and_hot_upgrades_legacy_trigger(self):
        """Carbon Blocker regression: deleting one meeting or source row must only purge orphan non-forgotten issues,
        preserving surviving issues (with owner_note/pinned/edited subject) and forgotten=true tombstones,
        and BusinessMemory init must automatically hot-upgrade an older buggy wb_v31_cascade_delete trigger.
        """
        from live.workbench_contracts import Utterance

        # 1) Simulate an existing DB that still has the legacy buggy trigger (workspace-wide DELETE on wb_memory_issue)
        legacy_buggy_sql = """CREATE TRIGGER wb_v31_cascade_delete
            AFTER DELETE ON records WHEN OLD.kind IN ('wb_meeting', 'wb_business_memory_source') BEGIN
              DELETE FROM records WHERE kind IN ('wb_memory_fact', 'wb_memory_lookup', 'wb_memory_fact_job')
                AND json_extract(data,'$.meeting_id')=CASE
                    WHEN OLD.kind='wb_meeting' THEN OLD.id
                    ELSE substr(OLD.id, instr(OLD.id, ':') + 1)
                END;
              DELETE FROM records WHERE kind='wb_memory_issue'
                AND json_extract(data,'$.project_id')=CASE
                    WHEN OLD.kind='wb_meeting' THEN json_extract(OLD.data,'$.project_id')
                    ELSE substr(OLD.id, 1, instr(OLD.id, ':') - 1)
                END;
            END"""
        with tempfile.TemporaryDirectory(prefix="vera-v31-trig-upgrade-") as tmp:
            root = Path(tmp)
            db_path = root / "state.sqlite3"
            app = create_app(
                db_path,
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False},
                },
            )
            wb = app.extensions["workbench"]
            store = wb.store
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            project = owner["project_id"]
            rid = wb.meeting_ask.current_recipient()["recipient_id"]

            # Install the legacy buggy trigger, then close and re-open stack to verify automatic hot-upgrade!
            with store.transaction() as db:
                db.execute("DROP TRIGGER IF EXISTS wb_v31_cascade_delete")
                db.execute(legacy_buggy_sql)
                installed_old = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='wb_v31_cascade_delete'",
                ).fetchone()[0]
                self.assertNotIn("forgotten", installed_old)

            wb.meeting_ask.close()
            store.close()

            app2 = create_app(
                db_path,
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False},
                },
            )
            wb2 = app2.extensions["workbench"]
            store2 = wb2.store
            self.addCleanup(store2.close)
            self.addCleanup(wb2.meeting_ask.close)
            owner2 = store2.authenticate("fixture-owner-0")
            bm2 = wb2.business_memory

            with store2.read_transaction() as db:
                upgraded_sql = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='wb_v31_cascade_delete'",
                ).fetchone()[0]
                self.assertEqual(upgraded_sql, bm2._V31_CASCADE_DELETE_TRIGGER_SQL)
                # Verify zero AFTER INSERT/UPDATE triggers were added for V3.1 cascade cleanup
                v31_trigs = db.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE '%v31%'",
                ).fetchall()
                self.assertEqual(len(v31_trigs), 1)
                self.assertIn("AFTER DELETE", v31_trigs[0][1])

            bm2.configure(
                owner2, rid, True,
                realtime=True, history=True, artifact_contract=1, cross_meeting_assist=True,
            )

            def _make_ended(title: str, quote: str, occurred_at: str) -> str:
                perms = MeetingPermissions(model=True, model_recipient=rid)
                m = wb2.create(
                    owner2,
                    NewMeeting(
                        title=title,
                        data_scope="synthetic",
                        permissions=perms,
                        occurred_at=occurred_at,
                        time_source="session_clock",
                        time_trusted=True,
                    ),
                    require_recipient=True,
                )
                mid_new = m["id"]
                wb2.utterance(owner2, mid_new, Utterance(segment_id="s1", text=quote))
                wb2.control(owner2, mid_new, "end")
                return mid_new

            # Surviving M1: Issue A (annotated with owner_note, pinned=True, custom edited subject) + forgotten Tombstone B
            m1 = _make_ended("星桥核心架构会", "星桥核心网关定为四台双活部署，沙箱日志保留三天。", "2026-11-10T10:00:00+08:00")
            bm2.ingest_v11_facts(
                owner2,
                m1,
                [
                    {
                        "id": "fact-a-m1",
                        "issue_id": "issue-star-gateway",
                        "kind": "decision",
                        "modality": "confirmed",
                        "initiative": "星桥",
                        "subject": "星桥核心网关",
                        "aspect_key": "equipment_quantity",
                        "scope": "生产环境",
                        "value": "四台双活部署",
                        "numeric_value": 4,
                        "unit": "台",
                        "evidence_ids": [1],
                    },
                    {
                        "id": "fact-b-m1",
                        "issue_id": "issue-star-sandbox-log",
                        "kind": "rule",
                        "modality": "confirmed",
                        "initiative": "星桥",
                        "subject": "星桥沙箱日志",
                        "aspect_key": "retention_days",
                        "scope": "测试环境",
                        "value": "保留三天",
                        "numeric_value": 3,
                        "unit": "天",
                        "evidence_ids": [1],
                    },
                ],
                recipient_id=rid,
            )
            bm2.apply_memory_correction(owner2, {
                "action": "edit",
                "issue_id": "issue-star-gateway",
                "owner_note": "人工核准备注：机柜双路供电已签字",
            })
            bm2.apply_memory_correction(owner2, {
                "action": "pin",
                "issue_id": "issue-star-gateway",
                "pinned": True,
            })
            with store2.transaction() as db:
                iss_a = bm2._read(db, _ISSUE, f"{project}:issue-star-gateway")
                iss_a["subject"] = "星桥核心网关（人工精修标题）"
                store2._put(db, _ISSUE, f"{project}:issue-star-gateway", iss_a)

            # Forget Issue B so it becomes a `forgotten=True` tombstone in wb_memory_issue
            bm2.apply_memory_correction(owner2, {
                "action": "forget",
                "issue_id": "issue-star-sandbox-log",
            })

            # Unrelated M2 (Issue C) & Unrelated M3 (Issue D)
            m2 = _make_ended("青杉临时周会", "青杉测试交换机采购两台。", "2026-11-12T10:00:00+08:00")
            bm2.ingest_v11_facts(
                owner2,
                m2,
                [{
                    "id": "fact-c-m2",
                    "issue_id": "issue-qingshan-switch",
                    "kind": "decision",
                    "modality": "confirmed",
                    "initiative": "青杉",
                    "subject": "青杉交换机",
                    "aspect_key": "equipment_quantity",
                    "scope": "测试环境",
                    "value": "两台",
                    "numeric_value": 2,
                    "unit": "台",
                    "evidence_ids": [1],
                }],
                recipient_id=rid,
            )
            m3 = _make_ended("蓝鲸单场讨论", "蓝鲸巡检周期暂定每周一次。", "2026-11-15T10:00:00+08:00")
            bm2.ingest_v11_facts(
                owner2,
                m3,
                [{
                    "id": "fact-d-m3",
                    "issue_id": "issue-bluewhale-patrol",
                    "kind": "rule",
                    "modality": "confirmed",
                    "initiative": "蓝鲸",
                    "subject": "蓝鲸巡检",
                    "aspect_key": "patrol_cycle",
                    "scope": "生产环境",
                    "value": "每周一次",
                    "evidence_ids": [1],
                }],
                recipient_id=rid,
            )

            # Case A: Physical DELETE of M2's `wb_business_memory_source` row ->
            # Orphan Issue C is cleaned, while Issue A (owner_note/pinned/subject), Tombstone B, and Issue D stay 100% intact!
            with store2.transaction() as db:
                db.execute(
                    "DELETE FROM records WHERE kind='wb_business_memory_source' AND id=?",
                    (f"{project}:{m2}",),
                )
            with store2.read_transaction() as db:
                self.assertIsNone(bm2._read(db, _FACT, f"{project}:fact-c-m2"))
                self.assertIsNone(bm2._read(db, _ISSUE, f"{project}:issue-qingshan-switch"))
                surviving_a = bm2._read(db, _ISSUE, f"{project}:issue-star-gateway")
                self.assertIsNotNone(surviving_a)
                self.assertEqual(surviving_a["owner_note"], "人工核准备注：机柜双路供电已签字")
                self.assertTrue(surviving_a["pinned"])
                self.assertEqual(surviving_a["subject"], "星桥核心网关（人工精修标题）")
                tombstone_b = bm2._read(db, _ISSUE, f"{project}:issue-star-sandbox-log")
                self.assertIsNotNone(tombstone_b)
                self.assertTrue(tombstone_b["forgotten"])
                self.assertIsNotNone(bm2._read(db, _ISSUE, f"{project}:issue-bluewhale-patrol"))

            # Case B: Physical DELETE of M3's `wb_meeting` row ->
            # Orphan Issue D is cleaned, while Issue A and Tombstone B stay 100% intact!
            with store2.transaction() as db:
                db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id=?", (m3,))
            with store2.read_transaction() as db:
                self.assertIsNone(bm2._read(db, _FACT, f"{project}:fact-d-m3"))
                self.assertIsNone(bm2._read(db, _ISSUE, f"{project}:issue-bluewhale-patrol"))
                surviving_a2 = bm2._read(db, _ISSUE, f"{project}:issue-star-gateway")
                self.assertIsNotNone(surviving_a2)
                self.assertEqual(surviving_a2["owner_note"], "人工核准备注：机柜双路供电已签字")
                self.assertTrue(surviving_a2["pinned"])
                self.assertEqual(surviving_a2["subject"], "星桥核心网关（人工精修标题）")
                tombstone_b2 = bm2._read(db, _ISSUE, f"{project}:issue-star-sandbox-log")
                self.assertIsNotNone(tombstone_b2)
                self.assertTrue(tombstone_b2["forgotten"])

            # Case C: Once ALL remaining meetings (M2 & M1) in the workspace are deleted,
            # both Issue A and Tombstone B are cleaned up cleanly with zero leaks!
            with store2.transaction() as db:
                db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id IN (?, ?)", (m2, m1))
            with store2.read_transaction() as db:
                self.assertIsNone(bm2._read(db, _ISSUE, f"{project}:issue-star-gateway"))
                self.assertIsNone(bm2._read(db, _ISSUE, f"{project}:issue-star-sandbox-log"))


if __name__ == "__main__":
    unittest.main()
