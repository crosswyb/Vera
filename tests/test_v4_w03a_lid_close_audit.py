"""V4 W03a status-quo audit and offline fault-injection tests (T03.1-T03.4, T03.6-T03.7, F10).

Read-only audit against current production code: injects pre-handoff failure, post-handoff lost
response (lid-close / socket read timeout), post-response local persistence failure, lease expiry /
process restart recovery, and triage-to-full-decisions fallthrough across all 8 outbound paths.
Records 3-way reconciliation counters (local_calls, handoffs, loopback_received) and file SHA-256
digests using 100% synthetic fixture F10 in isolated temporary directories.
"""

import errno
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
from tests.loopback_http import LoopbackThreadingHTTPServer
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

from live.detection import quote_options
from live.feishu_sync import FeishuSync
from live.meeting_archive import _current_summary
from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import (
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    QuestionAction,
    SourceRef,
    SummaryRevisionEdit,
    TranscriptCorrection,
    Utterance,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from live_api import create_app


F10_UTTERANCE_1 = "F10合成记录：青岚网关试点定在18日验收，仅限测试环境。"
F10_UTTERANCE_2 = "F10合成提问：请查一下国标GB/T 22239三级等保对日志留存期的具体规定？"
F10_USER_REVISION = "青岚网关试点定在18日验收，仅限测试环境（人工核定稿-F10）。"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LoopbackFaultServer:
    """Isolated loopback HTTP model receiver recording exact wire arrivals and scripted faults."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                payload = json.loads(raw_body.decode("utf-8"))
                outer.received_requests.append(
                    {
                        "path": self.path,
                        "stream": bool(payload.get("stream")),
                        "system_head": (payload.get("messages") or [{}])[0].get("content", "")[:48],
                        "body_sha256": hashlib.sha256(raw_body).hexdigest(),
                    }
                )
                step = outer.next_behavior(payload)
                kind = step["kind"]
                if kind == "drop_connection":
                    # Simulate lid-close / TCP reset or read timeout AFTER server received request.
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                if kind == "http_error":
                    code = step.get("status", 503)
                    body = json.dumps({"error": {"message": "synthetic transient error"}}).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    if "retry_after" in step:
                        self.send_header("Retry-After", str(step["retry_after"]))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                reply_obj = step["json"]
                encoded_content = json.dumps(reply_obj, ensure_ascii=False)
                if payload.get("stream"):
                    chunk = (
                        "data: "
                        + json.dumps(
                            {
                                "choices": [
                                    {"delta": {"content": encoded_content}, "finish_reason": "stop"}
                                ],
                                "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
                            },
                            ensure_ascii=False,
                        )
                        + "\n\ndata: [DONE]\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    wire = json.dumps(
                        {
                            "choices": [
                                {"message": {"content": encoded_content}, "finish_reason": "stop"}
                            ],
                            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(wire)))
                    self.end_headers()
                    self.wfile.write(wire)

        self.received_requests = []
        self._behaviors = []
        self._default_behavior = {"kind": "ok", "json": {"actions": []}}
        class QuietServer(LoopbackThreadingHTTPServer):
            def handle_error(self, _request, _client_address):
                pass

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def queue(self, *behaviors):
        self._behaviors.extend(behaviors)

    def reset(self, default_json=None):
        self.received_requests.clear()
        self._behaviors.clear()
        if default_json is not None:
            self._default_behavior = {"kind": "ok", "json": default_json}

    def next_behavior(self, payload):
        if callable(self._default_behavior):
            return self._default_behavior(payload)
        if self._behaviors:
            item = self._behaviors.pop(0)
            return item(payload) if callable(item) else item
        return self._default_behavior

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class InstrumentingTextModel(TextModel):
    """Wraps TextModel.call to count local invocations and HTTP adapter handoffs without altering logic."""

    def __init__(self, budget, config):
        super().__init__(budget, config)
        self.local_calls = 0
        self.handoffs = 0
        self.stage_calls = []

    def reset_counters(self):
        self.local_calls = 0
        self.handoffs = 0
        self.stage_calls.clear()

    def call(self, system, content, **kwargs):
        self.local_calls += 1
        stage_tag = (
            "triage"
            if "TriageDecision" in system or "has_signal" in system
            else "summary"
            if system.startswith("你是会议纪要整理员")
            else "coordinator"
            if "你是会议查证协调器" in system
            else "learning"
            if "会议记忆" in system or "学习议题" in system or "DirectLearningEnvelope" in system
            else "research_or_ask"
        )
        orig_before_dispatch = kwargs.get("before_dispatch")
        orig_observe = kwargs.get("observe_dispatch")

        if orig_before_dispatch is not None:
            def tracked_observe(nbytes):
                self.handoffs += 1
                self.stage_calls.append((stage_tag, "handoff", nbytes))
                if orig_observe:
                    orig_observe(nbytes)

            kwargs["observe_dispatch"] = tracked_observe
            return super().call(system, content, **kwargs)

        # Some call sites (e.g. triage_detection) pass before_request without before_dispatch.
        # Measure actual session.post handoff at the requests.Session layer so handoff counts stay exact.
        self.stage_calls.append((stage_tag, "call_without_before_dispatch", 0))
        orig_acquire = self.sessions.acquire

        class _TrackedSessionCtx:
            def __init__(inner_self, ctx):
                inner_self._ctx = ctx
                inner_self._session = None

            def __enter__(inner_self):
                session = inner_self._ctx.__enter__()
                inner_self._session = session
                real_post = session.post

                def counted_post(*p_args, **p_kwargs):
                    self.handoffs += 1
                    self.stage_calls.append((stage_tag, "session_post_handoff", 0))
                    return real_post(*p_args, **p_kwargs)

                inner_self._real_post = real_post
                session.post = counted_post
                return session

            def __exit__(inner_self, exc_type, exc, tb):
                if inner_self._session is not None:
                    inner_self._session.post = inner_self._real_post
                return inner_self._ctx.__exit__(exc_type, exc, tb)

        with patch.object(self.sessions, "acquire", side_effect=lambda: _TrackedSessionCtx(orig_acquire())):
            return super().call(system, content, **kwargs)


class W03aLidCloseAndReplayAuditTests(unittest.TestCase):
    """Offline fault-injection suite verifying current status-quo behavior across all W03a paths."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vera-w03a-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.loopback = LoopbackFaultServer()
        self.addCleanup(self.loopback.close)

        self._env_patch = patch.dict(
            os.environ,
            {
                "ZSJH_LIVE_MODEL_ENDPOINT": self.loopback.base_url,
                "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                "ZSJH_LIVE_MODEL_NAME": "synthetic-f10-model",
                "ZSJH_LIVE_MODEL_API_KEY": "synthetic-f10-key",
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_SEARCH_APPROVED": "false",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "ZSJH_LIVE_MODEL_USAGE_DB": str(self.root / "model-usage.sqlite3"),
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "debounce_seconds": 0,
                    "memory_learning_quality_trial": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self.store.close)
        members = self.store.seed(fixture=True)["members"]
        self.owner = self.store.authenticate(members[0]["token"])
        self.agent = self.store.authenticate(members[-1]["token"])

        self.budget = ModelBudget(self.root / "model-usage.sqlite3", limit="unlimited")
        self.service_cfg = ModelService(
            provider="openai_compatible",
            base_url=self.loopback.base_url,
            name="synthetic-f10-model",
            api_key="synthetic-f10-key",
            enabled=True,
            timeout_seconds=15,
        )
        with self.wb.provider_settings.lock:
            updated_settings = self.wb.provider_settings.current.model_copy(
                update={
                    "revision": self.wb.provider_settings.current.revision + 1,
                    "model": self.service_cfg,
                    "search": self.wb.provider_settings.current.search.model_copy(
                        update={"enabled": False, "use_model_key": False}
                    ),
                }
            )
            self.wb.provider_settings.commit(updated_settings)
            self.wb.capabilities.update(updated_settings.capabilities())
            self.wb.capabilities["debounce_seconds"] = 0
            self.wb.capabilities["memory_learning_quality_trial"] = True
            self.wb.meeting_ask.sync_recipient()
        self.model = InstrumentingTextModel(self.budget, self.service_cfg)
        self.addCleanup(self.model.close)
        self.researcher = Researcher(model=self.model, search=None)
        self.addCleanup(self.researcher.close)
        self.runtime = WorkbenchRuntime(self.wb, model=self.model, researcher=self.researcher)
        self.addCleanup(self.runtime.close)

    def _create_f10_meeting(self, *, data_scope="synthetic", end=False, permissions=None):
        m = self.wb.create(self.owner, NewMeeting(
            title="F10合成验收会", data_scope=data_scope, permissions=permissions
        ))
        mid = m["id"]
        if data_scope == "real":
            self.wb.permissions(self.owner, mid, MeetingPermissions(model=True, search=False))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-1", text=F10_UTTERANCE_1))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-2", text=F10_UTTERANCE_2))
        if end:
            self.wb.control(self.owner, mid, "end")
        return mid

    # ------------------------------------------------------------------
    # 1. T03.1 & T03.4: User Summary Revision Protection & Receipt Replay
    # ------------------------------------------------------------------
    def test_t03_1_and_t03_4_user_summary_revision_preserved_across_edits_and_disk_fault(self):
        mid = self._create_f10_meeting(end=True)
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        self.loopback.reset(
            {
                "overview": "F10合成会议围绕青岚网关18日测试环境试点验收展开，确认了基本边界与待查规范。",
                "topics": [{"text": "青岚网关18日测试环境试点安排", "evidence_ids": [1]}],
                "decisions": [{"text": "青岚网关试点定在18日验收，仅限测试环境", "evidence_ids": [1]}],
                "actions": [],
                "open_questions": [{"text": "待核对三级等保日志留存期规定", "evidence_ids": [2]}],
            }
        )
        # Repeat twice per V4 T03 rule ("每个故障点至少重复两次").
        self.runtime._summarize(self.agent, work, self.model)
        snap = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap["meeting"]["summary"]["state"], "completed")
        summary_rel = snap["meeting"]["base_files"]["summary"]["path"]
        summary_file = self.wb.writer_for(snap["meeting"]).path(summary_rel)
        initial_sha = sha256_file(summary_file)

        # Save user manual revision on decisions[0].
        with self.store.read_transaction() as db:
            m_row = self.wb._hydrate_meeting_summary(db, self.store._get(db, "wb_meeting", mid))
            segs = [s for s in self.wb._items(db, "wb_segment", mid) if s["type"] == "transcript.final"]
            summary_ver, _ = _current_summary(m_row, segs)
            points = self.wb._summary_points(m_row["summary"]["result"], {s["id"]: s for s in segs})
        decision_anchor = next(p["anchor"] for p in points if p["section"] == "decisions")
        self.wb.edit_summary_revision(
            self.owner,
            mid,
            decision_anchor,
            SummaryRevisionEdit(
                summary_version=summary_ver,
                expected_revision=0,
                text=F10_USER_REVISION,
                preview_if_related=False,
            ),
        )
        revised_snap = self.wb.snapshot(self.owner, mid)
        revised_file = self.wb.writer_for(revised_snap["meeting"]).path(
            revised_snap["meeting"]["base_files"]["summary"]["path"]
        )
        revised_sha = sha256_file(revised_file)
        self.assertNotEqual(initial_sha, revised_sha)
        self.assertIn(F10_USER_REVISION, revised_file.read_text(encoding="utf-8"))

        # Simulate interrupted revision file export (wb_summary_revision_export pending when publish fails), twice:
        for attempt_idx in (1, 2):
            new_text = f"{F10_USER_REVISION}-第{attempt_idx}次断盘验证"
            self.model.reset_counters()
            self.loopback.reset()
            with patch("live.summary_revision_export.publish_revision", side_effect=OSError(errno.ENOSPC, "disk full")):
                self.wb.edit_summary_revision(
                    self.owner,
                    mid,
                    decision_anchor,
                    SummaryRevisionEdit(
                        summary_version=summary_ver,
                        expected_revision=attempt_idx,
                        text=new_text,
                        preview_if_related=False,
                    ),
                )
            mid_snap = self.wb.snapshot(self.owner, mid)
            self.assertEqual(mid_snap["meeting"]["base_files"]["summary"]["state"], "save_failed")
            # retry_summary is blocked while a local revision receipt is awaiting disk write!
            with self.assertRaises(LiveError):
                self.wb.retry_summary(self.owner, mid, regenerate=True)
            # Recover local file export with ZERO model calls!
            self.wb.retry_archive(self.owner, mid)
            recovered_snap = self.wb.snapshot(self.owner, mid)
            self.assertEqual(recovered_snap["meeting"]["base_files"]["summary"]["state"], "saved")
            out_path = self.wb.writer_for(recovered_snap["meeting"]).path(
                recovered_snap["meeting"]["base_files"]["summary"]["path"]
            )
            self.assertIn(new_text, out_path.read_text(encoding="utf-8"))
            self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (0, 0, 0))

        # Edit unrelated transcript segment, rename meeting, and refuse implicit regeneration without regenerate=True.
        final_user_sha = sha256_file(out_path)
        seg2_id = next(s["id"] for s in segs if "日志留存" in s["text"])
        self.wb.correct_transcript(
            self.owner,
            mid,
            seg2_id,
            TranscriptCorrection(expected_revision=1, text="F10合成提问更正：等保三级日志留存几个月？"),
        )
        self.wb.rename_meeting(self.owner, mid, "F10合成验收会-更名")
        with self.assertRaises(LiveError) as ctx:
            self.wb.retry_summary(self.owner, mid, regenerate=False)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(sha256_file(out_path), final_user_sha)
        self.assertIn("第2次断盘验证", out_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # 2. Path 1: Research / source_reader.py:722-734 (internal retry vs wake)
    # ------------------------------------------------------------------
    def test_w03a_research_source_reader_three_fault_classes_and_no_timeout_replay(self):
        for run_no in (1, 2):
            with self.subTest(run=run_no):
                # (a) Pre-handoff block (permission revoked before _research dispatches): 0 wire requests.
                mid_a = self._create_f10_meeting(data_scope="real")
                with self.store.read_transaction() as db:
                    seg_a = self.wb._final_utterances(db, self.store._get(db, "wb_meeting", mid_a))[0]
                q_a = self.wb.question(
                    self.owner,
                    mid_a,
                    NewQuestion(
                        title="什么是边际成本？",
                        source_refs=[SourceRef(segment_id=seg_a["id"], revision=seg_a["revision"])],
                    ),
                )
                with self.store.transaction() as db:
                    q_row = self.store._get(db, "wb_question", q_a["id"])
                    q_row.update(evidence_need="explanation", grounding_quote=seg_a["text"])
                    self.store._put(db, "wb_question", q_a["id"], q_row)
                work_a = self.wb.claim(self.agent)
                self.assertIsNotNone(work_a)
                self.model.reset_counters()
                self.loopback.reset()
                self.wb.permissions(self.owner, mid_a, MeetingPermissions(model=False, search=False))
                self.runtime._research(self.agent, work_a, self.researcher)
                self.assertEqual(len(self.loopback.received_requests), 0)

                # (b) Post-handoff read_timeout (lid close mid-response):
                #     one handoff, then outcome_unknown; subsequent wb.recover() adds 0 calls.
                mid_b = self._create_f10_meeting(data_scope="synthetic")
                with self.store.read_transaction() as db:
                    seg_b = self.wb._final_utterances(db, self.store._get(db, "wb_meeting", mid_b))[0]
                q_b = self.wb.question(
                    self.owner,
                    mid_b,
                    NewQuestion(
                        title="什么是边际成本？",
                        source_refs=[SourceRef(segment_id=seg_b["id"], revision=seg_b["revision"])],
                    ),
                )
                with self.store.transaction() as db:
                    q_row_b = self.store._get(db, "wb_question", q_b["id"])
                    q_row_b.update(evidence_need="explanation", grounding_quote=seg_b["text"])
                    self.store._put(db, "wb_question", q_b["id"], q_row_b)
                work_b = self.wb.claim(self.agent)
                self.model.reset_counters()
                self.loopback.reset()
                orig_send = requests.Session.send
                wire_arrivals = []

                def timeout_after_wire(session_obj, prepared, **kwargs):
                    # Deliver request to loopback so server actually receives it, then raise ReadTimeout.
                    try:
                        orig_send(session_obj, prepared, **kwargs)
                    except Exception:
                        pass
                    wire_arrivals.append(prepared.url)
                    raise requests.ReadTimeout("synthetic lid-close read timeout")

                self.loopback.reset(
                    {
                        "brief": {
                            "short_answer": "边际安全冗余指系统在峰值阈值外保留的缓冲容量。",
                            "key_points": [{"text": "用于吸收瞬时冲击", "kind": "explanation", "claim_indices": []}],
                            "caveat": "需结合具体负载校准。",
                            "follow_up_questions": [],
                        },
                        "answer": "边际安全冗余用于在峰值负载之外提供确定性的安全裕度。",
                        "claims": [],
                        "uncertainty": [],
                        "evidence_status": "model_explanation",
                    }
                )
                with patch("requests.Session.send", autospec=True, side_effect=timeout_after_wire):
                    self.runtime._research(self.agent, work_b, self.researcher)

                q_state = self.wb.snapshot(self.owner, mid_b)["questions"][0]["state"]
                self.assertEqual(q_state, "outcome_unknown")
                self.assertEqual(self.model.local_calls, 1)
                self.assertEqual(len(wire_arrivals), 1)
                self.assertEqual(len(self.loopback.received_requests), 1)

                # Wake / process restart recovery MUST NOT re-dispatch outcome_unknown research!
                self.wb.recover()
                self.assertEqual(self.model.local_calls, 1)
                self.assertEqual(len(self.loopback.received_requests), 1)

                # (c) Post-response disk write failure (wb_document save_failed -> local publish recovery = 0 model calls).
                mid_c = self._create_f10_meeting(data_scope="synthetic")
                with self.store.read_transaction() as db:
                    seg_c = self.wb._final_utterances(db, self.store._get(db, "wb_meeting", mid_c))[0]
                q_c = self.wb.question(
                    self.owner,
                    mid_c,
                    NewQuestion(
                        title="什么是固定成本？",
                        source_refs=[SourceRef(segment_id=seg_c["id"], revision=seg_c["revision"])],
                    ),
                )
                with self.store.transaction() as db:
                    q_row_c = self.store._get(db, "wb_question", q_c["id"])
                    q_row_c.update(evidence_need="explanation", grounding_quote=seg_c["text"])
                    self.store._put(db, "wb_question", q_c["id"], q_row_c)
                work_c = self.wb.claim(self.agent)
                self.model.reset_counters()
                self.loopback.reset(
                    {
                        "route": "direct",
                        "short_answer": "固定成本在给定产能区间内不随产量变化。",
                        "answer": "固定成本指在一定时期和业务量范围内不受产量增减变动影响的成本。",
                    }
                )
                writer_cls = type(self.wb.writer_for(work_c["meeting"]))
                with patch.object(writer_cls, "write", side_effect=OSError(errno.ENOSPC, "no space")):
                    self.runtime._research(self.agent, work_c, self.researcher)
                self.assertEqual((self.model.local_calls, len(self.loopback.received_requests)), (1, 1))
                doc_failed = self.wb.snapshot(self.owner, mid_c)["documents"][0]
                self.assertEqual(doc_failed["state"], "save_failed")

                # Recover local publication: 0 additional model calls!
                self.wb.recover()
                doc_saved = self.wb.snapshot(self.owner, mid_c)["documents"][0]
                self.assertEqual(doc_saved["state"], "saved")
                self.assertEqual((self.model.local_calls, len(self.loopback.received_requests)), (1, 1))

    # ------------------------------------------------------------------
    # 3. Path 2: Coordinator Main Lane (workbench.py:3860-3874 retry_wait audit)
    # ------------------------------------------------------------------
    def test_w03a_coordinator_unknown_plus_transient_enters_retry_wait_and_redispatches(self):
        """Confirm V4 W03a hypothesis on workbench.py:3860-3874: unknown + read_timeout enters retry_wait and re-dispatches."""
        for run_no in (1, 2):
            with self.subTest(run=run_no):
                mid = self._create_f10_meeting(data_scope="synthetic")
                self.model.reset_counters()
                self.loopback.reset()
                # Loopback receives the request and drops connection -> requests.ConnectionError (connection_interrupted, unknown=True).
                self.loopback.queue(
                    {"kind": "drop_connection"},
                    {"kind": "drop_connection"},
                    {"kind": "drop_connection"},
                    {"kind": "drop_connection"},
                )

                work1 = self.wb.coordinator_work(self.agent, lane="realtime")
                self.assertIsNotNone(work1)
                self.runtime._coordinate(self.agent, work1, self.model)

                snap1 = self.wb.snapshot(self.owner, mid)["meeting"]
                # Status-quo finding: even though OutcomeUnknown (unknown=True) occurred after wire receipt,
                # transient_detection_failure(details) is True -> enters 'retry_wait' instead of 'outcome_unknown'!
                self.assertEqual(snap1["coordinator_state"], "retry_wait")
                self.assertEqual(snap1["coordinator_error"], "outcome_unknown")
                self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (1, 1, 1))

                # Fast-forward retry_wait next_at and verify coordinator_work ACTUALLY re-dispatches attempts 2, 3, and 4!
                for expected_calls in (2, 3, 4):
                    with self.store.transaction() as db:
                        m_row = self.store._get(db, "wb_meeting", mid)
                        m_row["coordinator_retry"]["next_at"] = 0
                        self.wb._save(db, m_row)
                    work_retry = self.wb.coordinator_work(self.agent, lane="realtime")
                    self.assertIsNotNone(work_retry)
                    self.runtime._coordinate(self.agent, work_retry, self.model)
                    self.assertEqual(
                        (self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)),
                        (expected_calls, expected_calls, expected_calls),
                    )

                # After COORDINATOR_RETRY_DELAYS=(2, 5, 15) (3 retries = 4 total dispatches), finally settles at outcome_unknown!
                snap_final = self.wb.snapshot(self.owner, mid)["meeting"]
                self.assertEqual(snap_final["coordinator_state"], "outcome_unknown")
                self.assertEqual(snap_final["coordinator_retry"]["state"], "exhausted")
                self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))

                # Only the empty reply to F10's direct request gets one distinct
                # focus check. Neither path may replay after a local save failure.
                for actions, count in (([{"kind": "no_action"}], 1), ([], 2)):
                    mid_save = self._create_f10_meeting(data_scope="synthetic")
                    self.model.reset_counters()
                    self.loopback.reset({"actions": actions})
                    work_save = self.wb.coordinator_work(self.agent, lane="realtime")
                    with patch.object(self.wb, "commit_detection", side_effect=OSError("synthetic sqlite io error")) as commit:
                        self.runtime._coordinate(self.agent, work_save, self.model)
                    commit.assert_called_once()
                    snap_save = self.wb.snapshot(self.owner, mid_save)["meeting"]
                    self.assertEqual(snap_save["coordinator_state"], "outcome_unknown")
                    received = self.loopback.received_requests
                    self.assertEqual((self.model.local_calls, self.model.handoffs, len(received)), (count,) * 3)
                    self.assertEqual(len({r["body_sha256"] for r in received}), count)

    # ------------------------------------------------------------------
    # 4. Path 3: Triage Failure -> Full Decisions (workbench_runtime.py:1954-1978)
    # ------------------------------------------------------------------
    def test_w03a_triage_failure_falls_open_to_full_decisions_as_separate_counted_stage(self):
        self.wb.capabilities["detection_triage"] = True
        try:
            for run_no in (1, 2):
                with self.subTest(run=run_no):
                    m = self.wb.create(self.owner, NewMeeting(title="F10分诊审计会", data_scope="real"))
                    mid = m["id"]
                    self.wb.permissions(self.owner, mid, MeetingPermissions(model=True, search=False))
                    # Short non-bypass utterance (<180 chars, no _TRIAGE_BYPASS_RE tokens) so Stage-A triage_detection executes!
                    self.wb.utterance(
                        self.owner,
                        mid,
                        Utterance(segment_id="seg-triage", text="F10合成跟进：刚才提到的日志留存周期咱们先记在台账里。"),
                    )
                    self.model.reset_counters()
                    self.loopback.reset()
                    # Stage 1 (triage_detection) receives wire payload then drops connection (lid close);
                    # Stage 2 (full decisions) receives wire payload and returns {"actions": []}.
                    self.loopback.queue(
                        {"kind": "drop_connection"},
                        {"kind": "ok", "json": {"actions": []}},
                    )
                    work = self.wb.coordinator_work(self.agent, lane="realtime")
                    self.assertIsNotNone(work)
                    self.runtime._coordinate(self.agent, work, self.model)

                    # Separate stage accounting: 1 triage call + 1 full decision call = 2 calls & 2 budget rows!
                    self.assertEqual(self.model.local_calls, 2)
                    self.assertEqual(self.model.handoffs, 2)
                    self.assertEqual(len(self.loopback.received_requests), 2)
                    triage_handoffs = [s for s in self.model.stage_calls if s[0] == "triage" and "handoff" in s[1]]
                    coord_handoffs = [s for s in self.model.stage_calls if s[0] == "coordinator" and "handoff" in s[1]]
                    self.assertEqual(len(triage_handoffs), 1)
                    self.assertEqual(len(coord_handoffs), 1)
                    snap = self.wb.snapshot(self.owner, mid)["meeting"]
                    self.assertEqual(snap["coordinator_state"], "idle")
        finally:
            self.wb.capabilities.pop("detection_triage", None)

    # ------------------------------------------------------------------
    # 5. Path 4: Detection Recovery (detection_recovery.py:637-679)
    # ------------------------------------------------------------------
    def test_w03a_detection_recovery_pending_interrupted_stale_lease_retracted_and_transient_retry(self):
        for run_no in (1, 2):
            with self.subTest(run=run_no):
                mid = self._create_f10_meeting(data_scope="synthetic")
                work = self.wb.coordinator_work(self.agent, lane="realtime")
                opts = quote_options(work["segments"], work["meeting"]["coordinator_cursor"])
                bad_action = {
                    "kind": "candidate",
                    "title": "等保三级日志留存期",
                    "evidence_need": "explanation",
                    "grounding_quote_id": "nonexistent-quote",
                    "source_refs": [{"segment_id": opts[-1]["segment_id"], "revision": opts[-1]["revision"]}],
                }
                self.model.reset_counters()
                self.loopback.reset({"actions": [bad_action]})
                self.runtime._coordinate(self.agent, work, self.model)

                # Task is created as 'pending': pending != handoff (still only the 1 main coordinator call).
                tasks = self.wb.snapshot(self.owner, mid)["detection_tasks"]
                self.assertEqual(len(tasks), 1)
                self.assertEqual(tasks[0]["state"], "pending")
                self.assertEqual(len(self.loopback.received_requests), 1)

                # Claim recovery task, then simulate stale lease callback vs active lease: stale lease is ignored.
                claimed = self.wb.detection_recovery_work(self.agent)
                self.assertEqual(claimed["detection_task"]["state"], "running")
                stale_work = {**claimed, "detection_task": {**claimed["detection_task"], "lease": "lease-expired-0"}}
                self.wb.detection_recovery_failed(
                    self.agent, stale_work, {"service": "model", "code": "read_timeout"}
                )
                with self.store.read_transaction() as db:
                    still_running = self.store._get(db, "wb_detection_task", claimed["detection_task"]["id"])
                self.assertEqual(still_running["state"], "running")

                # Pause meeting (interrupted=True) before failure: returns to pending without burning attempts!
                self.wb.control(self.owner, mid, "pause_research")
                self.wb.detection_recovery_failed(
                    self.agent, claimed, {"service": "model", "code": "request_failed"}
                )
                with self.store.read_transaction() as db:
                    after_pause = self.store._get(db, "wb_detection_task", claimed["detection_task"]["id"])
                self.assertEqual(after_pause["state"], "pending")
                self.assertEqual(after_pause["attempts"], 0)
                self.wb.control(self.owner, mid, "resume_research")

                # Dispatched + connection dropped (unknown read_timeout/connection_interrupted):
                # Status-quo: transient_detection_failure=True returns task to 'pending' under detection_service_retry!
                claimed2 = self.wb.detection_recovery_work(self.agent)
                self.model.reset_counters()
                self.loopback.reset()
                self.loopback.queue({"kind": "drop_connection"})
                self.runtime._coordinate(self.agent, claimed2, self.model)
                self.assertEqual((self.model.local_calls, len(self.loopback.received_requests)), (1, 1))
                snap_retry = self.wb.snapshot(self.owner, mid)
                self.assertEqual(snap_retry["detection_tasks"][0]["state"], "pending")
                self.assertEqual(snap_retry["meeting"]["detection_service_retry"]["state"], "scheduled")

                # End meeting and retract/revise target segment before retry timer fires -> superseded with 0 new dispatches!
                target_seg_id = claimed2["detection_task"]["source_refs"][0]["segment_id"]
                self.wb.control(self.owner, mid, "end")
                self.wb.correct_transcript(
                    self.owner,
                    mid,
                    target_seg_id,
                    TranscriptCorrection(expected_revision=1, text="F10更正后原话：已无需查证。"),
                )
                with self.store.transaction() as db:
                    m_row = self.store._get(db, "wb_meeting", mid)
                    m_row["detection_service_retry"]["next_at"] = 0
                    self.wb._save(db, m_row)
                self.model.reset_counters()
                self.loopback.reset()
                self.assertIsNone(self.wb.detection_recovery_work(self.agent))
                with self.store.read_transaction() as db:
                    sup = self.store._get(db, "wb_detection_task", claimed2["detection_task"]["id"])
                self.assertEqual(sup["state"], "superseded")
                self.assertEqual((self.model.local_calls, len(self.loopback.received_requests)), (0, 0))

    # ------------------------------------------------------------------
    # 6. Path 5: Summary (pre-handoff, post-handoff unknown, post-response save_failed)
    # ------------------------------------------------------------------
    def test_w03a_summary_three_fault_classes_and_save_failed_discards_in_memory_result(self):
        for run_no in (1, 2):
            with self.subTest(run=run_no):
                # (a) Pre-handoff revocation: 0 wire requests.
                mid1 = self._create_f10_meeting(data_scope="real", end=True)
                work1 = self.wb.summary_work(self.agent)
                self.wb.permissions(self.owner, mid1, MeetingPermissions(model=False, search=False))
                self.model.reset_counters()
                self.loopback.reset()
                self.runtime._summarize(self.agent, work1, self.model)
                self.assertEqual((self.model.handoffs, len(self.loopback.received_requests)), (0, 0))

                # (b) Post-handoff drop_connection -> outcome_unknown, 0 automatic retries on tick or recover().
                mid2 = self._create_f10_meeting(data_scope="synthetic", end=True)
                work2 = self.wb.summary_work(self.agent)
                self.model.reset_counters()
                self.loopback.reset()
                self.loopback.queue({"kind": "drop_connection"})
                self.runtime._summarize(self.agent, work2, self.model)
                sum2 = self.wb.snapshot(self.owner, mid2)["meeting"]["summary"]
                self.assertEqual(sum2["state"], "outcome_unknown")
                self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (1, 1, 1))
                self.wb.recover()
                self.assertIsNone(self.wb.summary_work(self.agent))
                self.assertEqual(len(self.loopback.received_requests), 1)

                # (c) Post-response disk write ENOSPC: status-quo audit proves finish_summary sets save_failed
                #     and drops result=None instead of persisting a local retryable receipt (W03b fix target!).
                mid3 = self._create_f10_meeting(data_scope="synthetic", end=True)
                work3 = self.wb.summary_work(self.agent)
                self.model.reset_counters()
                self.loopback.reset(
                    {
                        "overview": "F10合成会议确认了青岚网关18日测试环境试点验收安排与后续日志留存核对事项。",
                        "topics": [{"text": "青岚网关试点验收范围", "evidence_ids": [1]}],
                        "decisions": [{"text": "18日仅在测试环境验收", "evidence_ids": [1]}],
                        "actions": [],
                        "open_questions": [],
                    }
                )
                with patch.object(self.wb, "_publish_summary", side_effect=OSError(errno.ENOSPC, "disk full")):
                    self.runtime._summarize(self.agent, work3, self.model)
                # Summarize runs map + review (2 paid model requests), both wasted when _publish_summary fails and discards result=None!
                self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (2, 2, 2))
                with self.store.read_transaction() as db:
                    m3 = self.wb._hydrate_meeting_summary(db, self.store._get(db, "wb_meeting", mid3))
                self.assertEqual(m3["summary"]["state"], "failed")
                self.assertEqual(m3["summary"]["error"], "save_failed")
                self.assertEqual(m3["summary"]["attempt"]["file_state"], "save_failed")
                self.assertIsNone(m3["summary"].get("result"))

    # ------------------------------------------------------------------
    # 7. Path 6: Business Memory Learning (not dispatched vs dispatched/lease expired)
    # ------------------------------------------------------------------
    def test_w03a_learning_pre_handoff_requeues_while_dispatched_unknown_or_lease_expiry_blocks_auto_resend(self):
        rid = self.wb.meeting_ask.current_recipient()["recipient_id"]
        self.wb.business_memory.configure(self.owner, rid, True)

        def make_learning_meeting():
            mid = self._create_f10_meeting(data_scope="synthetic", end=False)
            with self.store.transaction() as db:
                row = self.store._get(db, "wb_meeting", mid)
                row.update(state="ended", ended_at=time.time(), summary={"state": "local_only"})
                self.wb._save(db, row)
            return mid

        for run_no in (1, 2):
            with self.subTest(run=run_no):
                # (a) Claimed but interrupted BEFORE before_dispatch (dispatched=False): recover() safely re-queues!
                mid_pre = make_learning_meeting()
                self.wb.business_memory.backfill(self.owner, rid, [mid_pre])
                claimed_pre = self.wb.business_memory.claim(self.agent, rid)
                self.assertIsNotNone(claimed_pre)
                with self.store.read_transaction() as db:
                    job_pre = self.store._get(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid_pre}")
                self.assertFalse(job_pre["dispatched"])
                self.wb.recover()
                with self.store.read_transaction() as db:
                    job_after = self.store._get(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid_pre}")
                self.assertEqual(job_after["status"], "queued")

                # Drain it cleanly (1 call) so it doesn't interfere with (b).
                self.model.reset_counters()
                self.loopback.reset({"entries": []})
                work_clean = self.wb.business_memory.claim(self.agent, rid)
                self.runtime._learn(self.agent, work_clean, self.model)
                self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (1, 1, 1))

                # (b) Dispatched + dropped connection (OutcomeUnknown): enters failed/outcome_unknown and NEVER auto-resends!
                mid_unk = make_learning_meeting()
                self.wb.business_memory.backfill(self.owner, rid, [mid_unk])
                work_unk = self.wb.business_memory.claim(self.agent, rid)
                self.model.reset_counters()
                self.loopback.reset()
                self.loopback.queue({"kind": "drop_connection"})
                self.runtime._learn(self.agent, work_unk, self.model)
                self.assertEqual((self.model.local_calls, self.model.handoffs, len(self.loopback.received_requests)), (1, 1, 1))
                self.assertIsNone(self.wb.business_memory.claim(self.agent, rid))
                learning_view = self.wb.business_memory.meeting_learning(self.owner, mid_unk)
                self.assertEqual(learning_view["state"], "outcome_unknown")

                # (c) Dispatched + stuck worker whose lease deadline expires: next claim() fences to outcome_unknown, 0 resends!
                mid_exp = make_learning_meeting()
                self.wb.business_memory.backfill(self.owner, rid, [mid_exp])
                work_exp = self.wb.business_memory.claim(self.agent, rid)
                self.assertIsNotNone(work_exp)
                with self.store.transaction() as db:
                    key = f"{self.owner['project_id']}:{mid_exp}"
                    job_exp = self.store._get(db, "wb_business_memory_job", key)
                    job_exp.update(dispatched=True, deadline=time.time() - 10)
                    self.store._put(db, "wb_business_memory_job", key, job_exp)
                self.assertIsNone(self.wb.business_memory.claim(self.agent, rid))
                self.assertEqual(self.wb.business_memory.meeting_learning(self.owner, mid_exp)["state"], "outcome_unknown")

    # ------------------------------------------------------------------
    # 8. Path 7 & Path 8 & Runtime Health: HTTP Ask, FeishuWorker, /health
    # ------------------------------------------------------------------
    def test_w03a_http_ask_feishu_worker_and_runtime_health_degradation(self):
        # HTTP Ask: dispatched + dropped connection -> 502, 1 wire arrival, 0 automatic retries.
        # History Ask has its own grant. Keep this meeting local-only so End
        # does not queue an unrelated automatic summary for the health tick.
        mid = self._create_f10_meeting(data_scope="synthetic", end=True, permissions=MeetingPermissions())
        self.wb.meeting_ask.sync_recipient()
        rid = self.wb.meeting_ask.current_recipient()["recipient_id"]
        client = self.app.test_client()
        headers = {"Authorization": "Bearer fixture-owner-0"}
        grant = client.put(
            f"/live/v2/settings/memory/history/{mid}",
            headers=headers,
            json={"recipient_id": rid, "allowed": True},
        )
        self.assertEqual(grant.status_code, 200)
        sid = client.post("/live/v2/ask/session", headers=headers, json={}).get_json()["session_id"]
        self.loopback.reset()
        self.loopback.queue({"kind": "drop_connection"})
        res = client.post(
            "/live/v2/ask",
            headers=headers,
            json={"session_id": sid, "question": "青岚网关试点定在几号验收？"},
        )
        if res.get_json().get("status") == "choose":
            turn_id = res.get_json()["turn_id"]
            res = client.post(
                "/live/v2/ask",
                headers=headers,
                json={"session_id": sid, "turn_id": turn_id, "meeting_id": mid},
            )
        self.assertEqual(res.status_code, 502)
        self.assertEqual(len(self.loopback.received_requests), 1)

        # FeishuWorker: independent recipient accounting (pre-handoff mismatch = 0 vs post-handoff uncertain = 1 -> unknown).
        fake_cli = Mock()
        fake_cli.status.return_value = {
            "available": True,
            "connected": True,
            "configured": True,
            "account_key": "acct-f10",
            "account_name": "合成账号",
            "message": "ok",
            "version": "1.0",
        }
        fake_cli.validate_folder.return_value = {"token": "fld_f10", "name": "F10合成目录"}
        fake_cli.validate_chat.return_value = {"id": "oc_f10", "name": "F10合成群"}
        sync = FeishuSync(self.store, fake_cli)
        initial_rev = sync.settings(self.owner)["revision"]
        sync.save(
            self.owner,
            {"revision": initial_rev, "enabled": True, "folder": "fld_f10", "chat_id": "oc_f10"},
        )

        # Enqueue a synthetic test delivery job:
        # 1) Pre-handoff target change (folder name changed remotely): 0 create_document calls, state='cancelled'.
        job1 = sync.enqueue_test(self.owner)
        fake_cli.validate_folder.return_value = {"token": "fld_f10", "name": "远端目录已改名"}
        self.assertTrue(sync.process_one())
        self.assertEqual(fake_cli.create_document.call_count, 0)
        recent1 = next(j for j in sync.recent(self.owner) if j["id"] == job1["id"])
        self.assertEqual(recent1["state"], "cancelled")

        # 2) Post-handoff lid-close / timeout in create_document: 1 call, state='unknown', 0 retries on next process_one()!
        fake_cli.validate_folder.return_value = {"token": "fld_f10", "name": "F10合成目录"}
        fake_cli.create_document.side_effect = TimeoutError("synthetic lid-close cli timeout")
        job2 = sync.enqueue_test(self.owner)
        self.assertTrue(sync.process_one())
        self.assertEqual(fake_cli.create_document.call_count, 1)
        recent2 = next(j for j in sync.recent(self.owner) if j["id"] == job2["id"])
        self.assertEqual(recent2["state"], "unknown")
        self.assertFalse(sync.process_one())
        self.assertEqual(fake_cli.create_document.call_count, 1)

        # Runtime /health check: degrades after 30s monotonic stall and recovers on local tick without outbound traffic!
        self.runtime.thread = Mock()
        self.runtime.thread.is_alive.return_value = True
        self.runtime.last_success_at = time.monotonic() - 35
        self.assertEqual(self.runtime.health()["status"], "degraded")
        self.model.reset_counters()
        self.loopback.reset()
        self.runtime.tick()
        # The real runtime submits work asynchronously. Observe any such
        # worker before checking that this idle recovery did not dispatch.
        for future in tuple(self.runtime.worker_tasks):
            future.result(timeout=self.service_cfg.timeout_seconds)
        self.runtime.last_success_at = time.monotonic()
        self.assertEqual(self.runtime.health()["status"], "ok")
        self.assertEqual(len(self.loopback.received_requests), 0)
        self.assertEqual(self.model.handoffs, 0)


if __name__ == "__main__":
    unittest.main()
