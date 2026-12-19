"""W01 verification: meeting runtime attribution, compaction survival, privacy, and external first-paint tool."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from live.meeting_archive import _backend_revision, runtime_identity
from live.provider_settings import SettingsUpdate
from live.workbench_cli import _ended_prunable_event_rowids
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    QuestionAction,
    Utterance,
)
from live.model_budget import ModelBudget
from live.workbench_runtime import TextModel
from tests.workbench_search_fixture import create_app
from tools.measure_first_paint import (
    FORBIDDEN_REPORT_KEYS,
    FirstPaintRecorder,
    correlate_database_stages,
    main as first_paint_cli_main,
)


HOST_COMMIT_A = "a" * 40
HOST_COMMIT_B = "b" * 40
BACKEND_COMMIT_FROZEN = "c" * 40
SYNTHETIC_SECRET = "sk-synthetic-never-record-998877"


class _LoopbackResponse:
    status_code = 200
    headers = {}

    def __init__(self, body_obj):
        self._payload = json.dumps(body_obj, ensure_ascii=False)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, _chunk_size):
        yield json.dumps({
            "choices": [{"message": {"content": self._payload}, "finish_reason": "stop"}]
        }).encode("utf-8")


class W01AttributionAndFirstPaintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "state.sqlite3"
        self.settings_path = self.root / "provider-settings.json"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.settings_path,
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "model_enabled": True,
                    "search_enabled": True,
                    "debounce_seconds": 0,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.settings = self.app.extensions["workbench_settings"]
        self.client = self.app.test_client()
        seeded = self.wb.store.seed(title="合成归因项目", fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seeded["members"]
        ]
        self.owner_headers = {"Authorization": "Bearer " + seeded["members"][0]["token"]}

    def _configure_model(self, base_url: str, model_name: str):
        current = self.settings.current
        update = SettingsUpdate.model_validate({
            "revision": current.revision,
            "model": {
                "enabled": True,
                "provider": "openai_compatible",
                "base_url": base_url,
                "name": model_name,
                "api_key": SYNTHETIC_SECRET,
            },
            "search": {
                "enabled": True,
                "provider": "tavily",
                "base_url": "https://search-synthetic.invalid",
                "use_model_key": False,
                "api_key": SYNTHETIC_SECRET,
            },
        })
        resp = self.client.put("/live/v2/settings", headers=self.owner_headers, json=update.model_dump())
        self.assertEqual(resp.status_code, 200, resp.json)
        return self.wb.meeting_ask.current_recipient()

    def _meeting_events(self, mid: str, event_type: str | None = None) -> list[dict]:
        with self.wb.store.read_transaction() as db:
            rows = db.execute("SELECT data FROM events WHERE meeting=? ORDER BY seq ASC", (mid,)).fetchall()
        events = [json.loads(r[0]) for r in rows]
        if event_type is not None:
            return [e for e in events if e.get("type") == event_type]
        return events

    def test_t01_1_two_builds_live_and_import_settings_regrant_compaction_and_disable_diagnostics(self):
        rec_a = self._configure_model("https://loopback-a.invalid/v1", "synthetic-model-a")
        frozen_bundle = self.root / "frozen-bundle"
        frozen_bundle.mkdir(mode=0o700)
        (frozen_bundle / "BACKEND_REVISION").write_text(BACKEND_COMMIT_FROZEN + "\n", encoding="utf-8")

        build_envs = [
            (
                "source_build",
                {
                    "VERA_RUNTIME_CFBundleShortVersionString": "0.2.3",
                    "VERA_RUNTIME_CFBundleVersion": "79",
                    "VERA_RUNTIME_ZSJHSourceRevision": HOST_COMMIT_A,
                },
                False,
            ),
            (
                "frozen_build",
                {
                    "VERA_RUNTIME_CFBundleShortVersionString": "0.2.4",
                    "VERA_RUNTIME_CFBundleVersion": "80",
                    "VERA_RUNTIME_ZSJHSourceRevision": HOST_COMMIT_B,
                },
                True,
            ),
        ]

        created_mids = []
        for label, env_vars, is_frozen in build_envs:
            for input_kind in ("live", "audio_file"):
                frozen_ctx = patch.object(sys, "frozen", True, create=True) if is_frozen else nullcontext()
                meipass_ctx = patch.object(sys, "_MEIPASS", str(frozen_bundle), create=True) if is_frozen else nullcontext()
                with patch.dict(os.environ, env_vars, clear=False), frozen_ctx, meipass_ctx:
                    perms = MeetingPermissions(
                        model=True,
                        model_recipient=rec_a["recipient_id"],
                        search=False,
                        auto_search=False,
                    )
                    m = self.wb.create(
                        self.owner,
                        NewMeeting(
                            title=f"合成会次-{label}-{input_kind}",
                            data_scope="real",
                            input_kind=input_kind,
                            permissions=perms,
                        ),
                        require_recipient=True,
                    )
                    mid = m["id"]
                    created_mids.append((mid, label, input_kind, is_frozen))

                    created_events = self._meeting_events(mid, "meeting.created")
                    self.assertEqual(len(created_events), 1)
                    payload = created_events[0]["payload"]
                    self.assertEqual(payload["input_kind"], input_kind)
                    rt = payload["runtime"]
                    self.assertEqual(rt["backend_mode"], "frozen" if is_frozen else "source")
                    self.assertEqual(rt["source"], HOST_COMMIT_B if is_frozen else HOST_COMMIT_A)
                    if is_frozen:
                        self.assertEqual(rt["backend_revision"], BACKEND_COMMIT_FROZEN)
                    else:
                        self.assertRegex(rt["backend_revision"], r"^[0-9a-f]{40}$")
                        self.assertNotEqual(rt["backend_revision"], HOST_COMMIT_A)

        # 1. Global setting switch to loopback-b alone does NOT emit meeting.permissions or switch meetings.
        rec_b = self._configure_model("https://loopback-b.invalid/v1", "synthetic-model-b")
        self.assertNotEqual(rec_a["recipient_id"], rec_b["recipient_id"])
        for mid, *_ in created_mids:
            self.assertEqual(self._meeting_events(mid, "meeting.permissions"), [])
            with self.wb.store.read_transaction() as db:
                stored_m = self.wb.store._get(db, "wb_meeting", mid)
                self.assertFalse(self.wb.meeting_model_allowed(db, stored_m))

        # 2. Actual re-grant records meeting.permissions with runtime + phase="permissions_updated",
        #    correlates with loopback receiver URL and summary.attempt, and survives event compaction.
        received_urls = []
        for mid, label, input_kind, is_frozen in created_mids:
            env_vars = dict(build_envs[1][1] if is_frozen else build_envs[0][1])
            frozen_ctx = patch.object(sys, "frozen", True, create=True) if is_frozen else nullcontext()
            meipass_ctx = patch.object(sys, "_MEIPASS", str(frozen_bundle), create=True) if is_frozen else nullcontext()
            with patch.dict(os.environ, env_vars, clear=False), frozen_ctx, meipass_ctx:
                self.wb.permissions(
                    self.owner,
                    mid,
                    MeetingPermissions(
                        model=True,
                        model_recipient=rec_b["recipient_id"],
                        search=False,
                        auto_search=False,
                    ),
                    require_recipient=True,
                )
                perm_events = self._meeting_events(mid, "meeting.permissions")
                self.assertEqual(len(perm_events), 1)
                self.assertEqual(perm_events[0]["payload"]["phase"], "permissions_updated")
                self.assertEqual(perm_events[0]["payload"]["runtime"]["backend_mode"], "frozen" if is_frozen else "source")

                if input_kind == "audio_file":
                    self.wb.begin_import(
                        self.agent,
                        mid,
                        AudioImport(import_id="imp1", file_name="synthetic.wav", duration_ms=2000, bytes=4096),
                    )
                    self.wb.audio(
                        self.agent,
                        mid,
                        AudioEvent(
                            meeting_id=mid,
                            capture_epoch="imp1",
                            stream_id="file-imp1",
                            seq=1,
                            type="transcript.final",
                            source="file",
                            occurred_at="2026-12-18T00:00:00Z",
                            segment_id="s1",
                            revision=1,
                            audio_start_ms=0,
                            audio_end_ms=1000,
                            text="合成导入讨论内容，先在本机核对。",
                        ),
                    )
                    self.wb.finish_import(
                        self.agent, mid, AudioImportFinish(import_id="imp1", state="completed")
                    )
                else:
                    self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="合成实时讨论内容，先在本机核对。"))

                # Generate >45 prunable coordinator.processed / audio.level events before ending to exercise compaction.
                with self.wb.store.transaction() as db:
                    m_obj = self.wb.store._get(db, "wb_meeting", mid)
                    for idx in range(45):
                        self.wb._event(db, m_obj, "coordinator.processed", {"cursor": idx, "action_count": 0, "continuation_required": False})
                    self.wb._save(db, m_obj)

                self.wb.control(self.owner, mid, "end")
                sum_work = self.wb.summary_work(self.agent)
                self.assertIsNotNone(sum_work)
                seg = sum_work["segments"][0]
                summary_draft = {
                    "overview": "本场为合成测试讨论。",
                    "topics": [{"text": "核对本机方案。", "evidence_ids": [1]}],
                    "decisions": [{"text": "先在本机核对。", "evidence_ids": [1]}],
                    "actions": [],
                    "open_questions": [],
                }

                def fake_post(url, **kwargs):
                    received_urls.append(url)
                    return _LoopbackResponse(summary_draft)

                model = TextModel(ModelBudget(self.root / "budget.sqlite3", limit="unlimited"), self.settings.current.model)
                self.addCleanup(model.close)
                with patch("requests.Session.post", side_effect=fake_post):
                    parsed = model.summarize(sum_work)
                self.assertEqual(parsed["decisions"][0]["source_refs"][0]["segment_id"], seg["id"])
                self.wb.finish_summary(self.agent, sum_work, result=parsed)

        self.assertTrue(all(u.startswith("https://loopback-b.invalid/v1") for u in received_urls))
        self.assertFalse(any("loopback-a" in u for u in received_urls))
        self.assertEqual(len(received_urls), 8)  # 4 meetings * (draft + review pass)

        # Compact ended events and re-verify attribution events remain intact.
        with self.wb.store.transaction() as db:
            prunable_rowids, _ = _ended_prunable_event_rowids(db)
            self.assertGreater(len(prunable_rowids), 0)
            placeholders = ",".join("?" for _ in prunable_rowids)
            db.execute(f"DELETE FROM events WHERE rowid IN ({placeholders})", prunable_rowids)

        for mid, _, input_kind, is_frozen in created_mids:
            created_after = self._meeting_events(mid, "meeting.created")
            perms_after = self._meeting_events(mid, "meeting.permissions")
            attempts_after = self._meeting_events(mid, "summary.attempt")
            self.assertEqual(len(created_after), 1)
            self.assertEqual(created_after[0]["payload"]["input_kind"], input_kind)
            self.assertEqual(len(perms_after), 1)
            self.assertEqual(perms_after[0]["payload"]["phase"], "permissions_updated")
            self.assertGreaterEqual(len(attempts_after), 1)
            expected_mode = "frozen" if is_frozen else "source"
            self.assertEqual(created_after[0]["payload"]["runtime"]["backend_mode"], expected_mode)
            self.assertEqual(perms_after[0]["payload"]["runtime"]["backend_mode"], expected_mode)
            # summary.attempt preserves the minimal 3-key runtime_identity() contract while matching host source/version/build
            self.assertEqual(set(attempts_after[-1]["payload"]["runtime"]), {"version", "build", "source"})
            self.assertEqual(
                attempts_after[-1]["payload"]["runtime"]["source"],
                perms_after[0]["payload"]["runtime"]["source"],
            )

        # 3. Unknown backend commit is never guessed from host ZSJHSourceRevision;
        #    no-arg runtime_identity() preserves exact 3-key shape.
        empty_dir = self.root / "no-git-checkout"
        empty_dir.mkdir(mode=0o700)
        with patch.dict(os.environ, {"VERA_RUNTIME_ZSJHSourceRevision": HOST_COMMIT_A}, clear=False):
            self.assertEqual(set(runtime_identity()), {"version", "build", "source"})
            self.assertEqual(_backend_revision(frozen=False, repo_root=empty_dir), "未知")
            self.assertEqual(_backend_revision(frozen=True, bundle_root=empty_dir), "未知")
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "_MEIPASS", str(empty_dir), create=True), \
                 patch.object(sys, "executable", str(empty_dir / "zsjh-workbench-backend")):
                ident = runtime_identity(include_backend=True)
                self.assertEqual(ident["source"], HOST_COMMIT_A)
                self.assertEqual(ident["backend_mode"], "frozen")
                self.assertEqual(ident["backend_revision"], "未知")

        build_script = (Path(__file__).resolve().parents[1] / "tools" / "build_workbench_backend.sh").read_text(encoding="utf-8")
        self.assertIn("BACKEND_REVISION", build_script)
        self.assertIn('--add-data "$task_backend_revision_file:."', build_script)

        # 4. VERA_DISABLE_SUMMARY_DIAGNOSTICS=1 adds zero diagnostic fields.
        with patch.dict(os.environ, {
            "VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1",
            "VERA_RUNTIME_CFBundleShortVersionString": "0.2.4",
            "VERA_RUNTIME_CFBundleVersion": "80",
            "VERA_RUNTIME_ZSJHSourceRevision": HOST_COMMIT_B,
        }, clear=False):
            m_off = self.wb.create(
                self.owner,
                NewMeeting(
                    title="关闭诊断合成会议",
                    data_scope="real",
                    permissions=MeetingPermissions(model=True, model_recipient=rec_b["recipient_id"]),
                ),
                require_recipient=True,
            )
            mid_off = m_off["id"]
            self.wb.permissions(
                self.owner,
                mid_off,
                MeetingPermissions(model=False, search=False, auto_search=False),
            )
            self.wb.utterance(self.owner, mid_off, Utterance(segment_id="s1", text="关闭诊断原话。"))
            self.wb.control(self.owner, mid_off, "end")

        created_off = self._meeting_events(mid_off, "meeting.created")
        perms_off = self._meeting_events(mid_off, "meeting.permissions")
        attempts_off = self._meeting_events(mid_off, "summary.attempt")
        self.assertEqual(len(created_off), 1)
        self.assertEqual(created_off[0]["payload"], {"data_scope": "real"})
        self.assertEqual(len(perms_off), 1)
        self.assertEqual(perms_off[0]["payload"], {"model": False, "search": False, "auto_search": False})
        self.assertEqual(attempts_off, [])

    def test_lease_timeout_without_dispatch_is_not_a_transport_event(self):
        mid = self.wb.create(self.owner, NewMeeting(title="无网络超时", data_scope="synthetic"))["id"]
        q = self.wb.question(self.owner, mid, NewQuestion(title="仅领取任务"))
        work = self.wb.claim(self.agent)
        self.wb.reap_orphan_research_leases(
            active_lease_ids=set(), claimed_lease_ids={work["question"]["lease_id"]})
        recorder = FirstPaintRecorder()
        recorder.record_action(mid, q["id"], 1, 1)
        with self.wb.store.read_transaction() as db:
            correlate_database_stages(db, mid, recorder, only_tracked=True)
        result = recorder.report()
        self.assertEqual(result["counts"]["handoff"], 0)
        self.assertEqual(result["counts"]["returned"], 0)
        self.assertEqual(result["unrendered"][0]["database_stages"], ["claimed", "failed"])

    def test_unversioned_events_never_attach_to_a_queued_retry(self):
        from live.source_reader import DemoResearcher

        mid = self.wb.create(self.owner, NewMeeting(title="旧事件", data_scope="synthetic"))["id"]
        q = self.wb.question(self.owner, mid, NewQuestion(title="合成重试"))
        with patch.dict(os.environ, {"VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1"}):
            work = self.wb.claim(self.agent)
            result = DemoResearcher().run({**work["meeting"], "mode": "demo"}, work["question"], lambda _: None)
            self.wb.finish(self.agent, work, result)
        retry = self.wb.action(self.owner, q["id"], QuestionAction(action="retry", expected_version=1))
        recorder = FirstPaintRecorder()
        recorder.record_action(mid, q["id"], retry["version"], retry["generation"])
        with self.wb.store.read_transaction() as db:
            correlate_database_stages(db, mid, recorder, only_tracked=True)
        report = recorder.report()
        self.assertEqual(report["unrendered"][0]["database_stages"], [])
        self.assertEqual([s["stage"] for s in report["unmatched_backend_stages"]], ["claimed", "completed", "saved"])
        self.assertTrue(all(s["generation"] is None for s in report["unmatched_backend_stages"]))

    def test_malformed_attempt_ids_do_not_turn_into_generation_one(self):
        mid = self.wb.create(self.owner, NewMeeting(title="旧数据归因", data_scope="synthetic"))["id"]
        qid = self.wb.question(self.owner, mid, NewQuestion(title="未执行的第一代"))["id"]
        recorder = FirstPaintRecorder()
        recorder.record_action(mid, qid, 1, 1)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            for invalid in (True, "1", 1.2, 0, -1, None):
                self.wb._event(db, meeting, "document.saved", dict(question_id=qid, version=1, generation=invalid))
            self.wb._save(db, meeting)
        with self.wb.store.read_transaction() as db:
            self.assertEqual(correlate_database_stages(db, mid, recorder), [])
        recorder.ingest_trace([
            dict(event="backend_stage", stage="handoff", meeting_id=mid, question_id=qid, version=True, generation=1),
            dict(event="backend_stage", stage="returned", meeting_id=mid, question_id=qid, version=1),
        ])
        report = recorder.report()
        self.assertEqual(report["counts"]["total_attempts"], 1)
        self.assertEqual(len(report["unmatched_backend_stages"]), 8)
        for stage in ("handoff", "returned", "saved"):
            self.assertEqual(report["counts"][stage], 0)

    def test_t01_2_external_first_paint_tool_dedup_buckets_and_stage_correlation(self):
        mid = self.wb.create(self.owner, NewMeeting(title="首显统计合成会议", data_scope="synthetic"))["id"]
        q_saved = self.wb.question(self.owner, mid, NewQuestion(title="已存未显示合成题", public_query="synthetic saved"))
        q_failed = self.wb.question(self.owner, mid, NewQuestion(title="失败合成题", public_query="synthetic fail"))
        q_queued = self.wb.question(self.owner, mid, NewQuestion(title="排队合成题", public_query="synthetic queued"))

        from live.source_reader import DemoResearcher
        w1 = self.wb.claim(self.agent)
        self.assertEqual(w1["question"]["id"], q_saved["id"])
        res = DemoResearcher().run({**w1["meeting"], "mode": "demo"}, w1["question"], lambda _: None)
        self.wb.finish(self.agent, w1, res)

        w2 = self.wb.claim(self.agent)
        self.assertEqual(w2["question"]["id"], q_failed["id"])
        self.wb.fail(self.agent, w2, "request_failed")

        clock_now = [10.0]
        recorder = FirstPaintRecorder(clock=lambda: clock_now[0])
        with self.wb.store.read_transaction() as db:
            correlated = correlate_database_stages(db, mid, recorder=recorder)
        stages_by_q = {}
        for row in correlated:
            stages_by_q.setdefault(row["question_id"], []).append(row["stage"])
        self.assertEqual(stages_by_q[q_saved["id"]], ["claimed", "completed", "saved"])
        self.assertEqual(stages_by_q[q_failed["id"]], ["claimed", "failed"])
        self.assertNotIn(q_queued["id"], stages_by_q)

        # 1. Queued & unrendered
        recorder.record_action(mid, q_queued["id"], 1, 1, at_ms=1000.0, manual=True)
        recorder.observe_card(mid, q_queued["id"], 1, 1, rendered=False, window_focused=True, in_viewport=True, at_ms=1050.0)

        # 2. Failed & rendered outside viewport -> rendered_unseen
        recorder.record_action(mid, q_failed["id"], 1, 1, at_ms=1000.0)
        recorder.observe_card(mid, q_failed["id"], 1, 1, rendered=True, window_focused=True, in_viewport=False, at_ms=1080.0)

        # 3. Saved in DB, never rendered in UI -> unrendered (first_paint = 0)
        recorder.record_action(mid, q_saved["id"], 1, 1, at_ms=1000.0)

        # 4. Background unfocused window -> rendered_unseen, first_paint = 0
        recorder.record_action(mid, "q-bg", 1, 1, at_ms=2000.0)
        self.assertFalse(recorder.observe_card("m-other" if False else mid, "q-bg", 1, 1,
            rendered=True, window_focused=False, in_viewport=True, next_frame_readable=True, at_ms=2040.0))

        # 5. Collapsed inferred group -> rendered_unseen, first_paint = 0
        recorder.record_action(mid, "q-collapsed", 1, 1, at_ms=2000.0)
        self.assertFalse(recorder.observe_card(mid, "q-collapsed", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=True, next_frame_readable=True, at_ms=2040.0))

        # 6. Two-frame confirmation + repeated collapse & re-expand -> recorded ONCE per (meeting, question, version, generation)
        recorder.record_action(mid, "q-toggle", 1, 1, at_ms=3000.0, manual=True, expected_in_viewport=True)
        # Single transient frame followed by collapse does NOT count:
        self.assertFalse(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=False, at_ms=3020.0))
        self.assertFalse(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=True, at_ms=3036.0))
        # Now visible across two consecutive frames at 3100ms -> 3116ms:
        self.assertFalse(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=False, at_ms=3100.0))
        self.assertTrue(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=False, at_ms=3116.0))
        # Re-collapse and re-expand same generation -> must NOT record again:
        self.assertFalse(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=True, at_ms=3200.0))
        self.assertFalse(recorder.observe_card(mid, "q-toggle", 1, 1,
            rendered=True, window_focused=True, in_viewport=True, collapsed=False, next_frame_readable=True, at_ms=3250.0))
        # New generation (1, 2) DOES record its own first paint once:
        recorder.record_action(mid, "q-toggle", 1, 2, at_ms=4000.0, manual=True)
        self.assertTrue(recorder.observe_card(mid, "q-toggle", 1, 2,
            rendered=True, window_focused=True, in_viewport=True, collapsed=False, next_frame_readable=True, at_ms=4090.0))

        rep = recorder.report()
        self.assertEqual(rep["counts"]["claimed"], 2)
        self.assertEqual(rep["counts"]["handoff"], 0)
        self.assertEqual(rep["counts"]["returned"], 0)
        self.assertEqual(rep["counts"]["saved"], 1)
        self.assertEqual(rep["counts"]["first_paint"], 2)
        self.assertEqual(rep["counts"]["unrendered"], 2)       # q_queued, q_saved
        self.assertEqual(rep["counts"]["rendered_unseen"], 3)  # q_failed, q-bg, q-collapsed
        self.assertEqual(rep["counts"]["visible"], 2)          # q-toggle (v1,g1) and (v1,g2)

        visible_by_gen = {(v["question_id"], v["version"], v["generation"]): v["action_to_visible_ms"] for v in rep["visible"]}
        self.assertEqual(visible_by_gen[("q-toggle", 1, 1)], 100.0)
        self.assertEqual(visible_by_gen[("q-toggle", 1, 2)], 90.0)

        # CLI trace file execution check
        trace_path = self.root / "trace.jsonl"
        trace_path.write_text(
            "\n".join([
                json.dumps({"event": "action", "meeting_id": mid, "question_id": q_saved["id"], "version": 1, "generation": 1, "at_ms": 100.0, "manual": True}),
                json.dumps({"event": "backend_stage", "meeting_id": mid, "question_id": q_saved["id"], "version": 1, "generation": 1, "seq": 200, "stage": "handoff"}),
                json.dumps({"event": "backend_stage", "meeting_id": mid, "question_id": q_saved["id"], "version": 1, "generation": 1, "seq": 201, "stage": "returned"}),
                json.dumps({"event": "frame", "meeting_id": mid, "question_id": q_saved["id"], "version": 1, "generation": 1, "at_ms": 145.0, "rendered": True, "window_focused": True, "in_viewport": True, "next_frame_readable": True, "manual": True}),
            ]),
            encoding="utf-8",
        )
        from io import StringIO
        buf = StringIO()
        with patch("sys.stdout", buf):
            rc = first_paint_cli_main([str(trace_path), "--database", str(self.db_path), "--meeting-id", mid])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["counts"]["total_attempts"], 1)
        self.assertEqual(cli_out["counts"]["unrendered"], 0)
        self.assertEqual(cli_out["counts"]["visible"], 1)
        self.assertEqual(cli_out["visible"][0]["backend_stages"], ["handoff", "returned"])
        self.assertEqual(cli_out["visible"][0]["database_stages"], ["claimed", "completed", "saved"])
        for stage in ("handoff", "returned", "saved"):
            self.assertEqual(cli_out["counts"][stage], 1)
        self.assertEqual(cli_out["visible"][0]["action_to_visible_ms"], 45.0)
        self.assertEqual(
            [(s["question_id"], s["stage"]) for s in cli_out["unmatched_backend_stages"]],
            [(q_failed["id"], "claimed"), (q_failed["id"], "failed")],
        )

    def test_p1_3_multi_generation_retry_timeout_correlation_unmatched_history_and_diag_opt_out(self):
        from io import StringIO
        from live.source_reader import DemoResearcher

        mid = self.wb.create(self.owner, NewMeeting(title="多代次归因合成会议", data_scope="synthetic"))["id"]

        # 1) Historical completed question (NOT included in external UI trace -> must go to unmatched_backend_stages, never unrendered)
        q_hist = self.wb.question(self.owner, mid, NewQuestion(title="历史完成合成题", public_query="historic q"))
        w_hist = self.wb.claim(self.agent)
        res_hist = DemoResearcher().run({**w_hist["meeting"], "mode": "demo"}, w_hist["question"], lambda _: None)
        self.wb.finish(self.agent, w_hist, res_hist)

        # 2) Multi-generation question:
        #    - Attempt 1 (v=1, g=1): claim -> stage("synthesizing") -> orphan lease timeout reap (bumps DB generation to 2, event stays g=1)
        #    - Retry 1 -> Attempt 2 (v=1, g=3): claim -> fail("request_failed") (event stays g=3)
        #    - Retry 2 -> Attempt 3 (v=1, g=4): claim -> stage("synthesizing") -> finish -> document.saved (all events carry g=4)
        q_multi = self.wb.question(self.owner, mid, NewQuestion(title="多代次重试超时合成题", public_query="multi gen q"))
        w_g1 = self.wb.claim(self.agent)
        self.assertEqual((w_g1["question"]["version"], w_g1["question"]["generation"]), (1, 1))
        self.wb.stage(self.agent, w_g1, "synthesizing")
        reaped = self.wb.reap_orphan_research_leases(
            active_lease_ids=set(),
            claimed_lease_ids={w_g1["question"]["lease_id"]},
        )
        self.assertEqual(reaped, 1)

        retried_g3 = self.wb.action(self.owner, q_multi["id"], QuestionAction(action="retry", expected_version=1))
        self.assertEqual(retried_g3["generation"], 3)
        w_g3 = self.wb.claim(self.agent)
        self.assertEqual((w_g3["question"]["version"], w_g3["question"]["generation"]), (1, 3))
        self.wb.fail(self.agent, w_g3, "request_failed")

        retried_g4 = self.wb.action(self.owner, q_multi["id"], QuestionAction(action="retry", expected_version=1))
        self.assertEqual(retried_g4["generation"], 4)
        w_g4 = self.wb.claim(self.agent)
        self.assertEqual((w_g4["question"]["version"], w_g4["question"]["generation"]), (1, 4))
        self.wb.stage(self.agent, w_g4, "synthesizing")
        res_g4 = DemoResearcher().run({**w_g4["meeting"], "mode": "demo"}, w_g4["question"], lambda _: None)
        self.wb.finish(self.agent, w_g4, res_g4)

        # Also verify document.save_failed carries version/generation when diagnostics enabled
        q_save_err = self.wb.question(self.owner, mid, NewQuestion(title="保存失败合成题", public_query="save fail q"))
        w_se = self.wb.claim(self.agent)
        res_se = DemoResearcher().run({**w_se["meeting"], "mode": "demo"}, w_se["question"], lambda _: None)
        with patch.object(self.wb.writer_for(w_se["meeting"]), "write", side_effect=OSError("synthetic disk error")):
            self.wb.finish(self.agent, w_se, res_se)
        save_failed_ev = self._meeting_events(mid, "document.save_failed")
        self.assertEqual(len(save_failed_ev), 1)
        self.assertEqual(save_failed_ev[0]["payload"]["version"], 1)
        self.assertEqual(save_failed_ev[0]["payload"]["generation"], 1)

        # Trace covers ONLY q_multi's 3 attempts (g=1, g=3, g=4), omitting q_hist and q_save_err
        trace_path = self.root / "multi_gen_trace.jsonl"
        trace_path.write_text(
            "\n".join([
                json.dumps({"event": "action", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 1, "at_ms": 100.0, "manual": True}),
                json.dumps({"event": "frame", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 1, "at_ms": 150.0, "rendered": True, "window_focused": True, "in_viewport": False}),
                json.dumps({"event": "action", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 3, "at_ms": 300.0, "manual": True}),
                json.dumps({"event": "frame", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 3, "at_ms": 340.0, "rendered": True, "window_focused": True, "in_viewport": False}),
                json.dumps({"event": "action", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 4, "at_ms": 500.0, "manual": True}),
                json.dumps({"event": "frame", "meeting_id": mid, "question_id": q_multi["id"], "version": 1, "generation": 4, "at_ms": 560.0, "rendered": True, "window_focused": True, "in_viewport": True, "next_frame_readable": True, "manual": True}),
            ]),
            encoding="utf-8",
        )
        buf = StringIO()
        with patch("sys.stdout", buf):
            rc = first_paint_cli_main([str(trace_path), "--database", str(self.db_path), "--meeting-id", mid])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["counts"]["total_attempts"], 3)
        self.assertEqual(out["counts"]["unrendered"], 0)
        self.assertEqual(out["counts"]["rendered_unseen"], 2)
        self.assertEqual(out["counts"]["visible"], 1)

        unseen_by_gen = {item["generation"]: item["database_stages"] for item in out["rendered_unseen"]}
        self.assertEqual(unseen_by_gen[1], ["claimed", "synthesizing", "failed"])
        self.assertEqual(unseen_by_gen[3], ["claimed", "failed"])
        self.assertEqual(out["visible"][0]["generation"], 4)
        self.assertEqual(out["visible"][0]["database_stages"], ["claimed", "synthesizing", "completed", "saved"])
        self.assertEqual(out["visible"][0]["action_to_visible_ms"], 60.0)

        unmatched_qids = {item["question_id"] for item in out["unmatched_backend_stages"]}
        self.assertEqual(unmatched_qids, {q_hist["id"], q_save_err["id"]})

        # 3) VERA_DISABLE_SUMMARY_DIAGNOSTICS=1 adds zero version/generation fields on all 6 research/document events
        with patch.dict(os.environ, {"VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1"}, clear=False):
            mid_off = self.wb.create(self.owner, NewMeeting(title="关闭诊断查证合成会", data_scope="synthetic"))["id"]
            q_off_ok = self.wb.question(self.owner, mid_off, NewQuestion(title="关闭诊断成功题", public_query="off ok"))
            w_off_ok = self.wb.claim(self.agent)
            self.wb.stage(self.agent, w_off_ok, "synthesizing")
            res_off_ok = DemoResearcher().run({**w_off_ok["meeting"], "mode": "demo"}, w_off_ok["question"], lambda _: None)
            self.wb.finish(self.agent, w_off_ok, res_off_ok)

            q_off_fail = self.wb.question(self.owner, mid_off, NewQuestion(title="关闭诊断失败题", public_query="off fail"))
            w_off_fail = self.wb.claim(self.agent)
            self.wb.fail(self.agent, w_off_fail, "request_failed")

            q_off_sf = self.wb.question(self.owner, mid_off, NewQuestion(title="关闭诊断存盘失败题", public_query="off sf"))
            w_off_sf = self.wb.claim(self.agent)
            res_off_sf = DemoResearcher().run({**w_off_sf["meeting"], "mode": "demo"}, w_off_sf["question"], lambda _: None)
            with patch.object(self.wb.writer_for(w_off_sf["meeting"]), "write", side_effect=OSError("synthetic disk error")):
                self.wb.finish(self.agent, w_off_sf, res_off_sf)

        for ev_type in (
            "research.started",
            "research.synthesizing",
            "research.completed",
            "research.failed",
            "document.saved",
            "document.save_failed",
        ):
            evs = self._meeting_events(mid_off, ev_type)
            self.assertGreaterEqual(len(evs), 1, f"Missing {ev_type}")
            for ev in evs:
                self.assertNotIn("version", ev["payload"], f"{ev_type} leaked version when disabled")
                self.assertNotIn("generation", ev["payload"], f"{ev_type} leaked generation when disabled")

    def test_t01_3_privacy_no_titles_utterances_keys_urls_paths_or_orphans_on_switch_delete_restart(self):
        sensitive_title = "绝密合成标题-ALPHA77"
        sensitive_utterance = "绝密合成原话-BRAVO88"
        sensitive_url = "https://private-provider.synthetic.invalid/v1"
        rec = self._configure_model(sensitive_url, "synthetic-private-model")

        m1 = self.wb.create(
            self.owner,
            NewMeeting(
                title=sensitive_title,
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"]),
            ),
            require_recipient=True,
        )
        m2 = self.wb.create(
            self.owner,
            NewMeeting(title="切换目标合成会", data_scope="synthetic"),
        )
        mid1, mid2 = m1["id"], m2["id"]
        self.wb.utterance(self.owner, mid1, Utterance(segment_id="sec-seg", text=sensitive_utterance))
        self.wb.permissions(self.owner, mid1, MeetingPermissions(model=False, search=False, auto_search=False))
        self.wb.control(self.owner, mid1, "end")

        # Audit diagnostic events (meeting.created, meeting.permissions, summary.attempt) for zero sensitive data
        for ev_type in ("meeting.created", "meeting.permissions", "summary.attempt"):
            for ev in self._meeting_events(mid1, ev_type):
                serialized = json.dumps(ev, ensure_ascii=False)
                self.assertNotIn(sensitive_title, serialized)
                self.assertNotIn(sensitive_utterance, serialized)
                self.assertNotIn(SYNTHETIC_SECRET, serialized)
                self.assertNotIn(sensitive_url, serialized)
                self.assertNotIn(str(self.root), serialized)

        # Audit first-paint report keys & serialized output
        rec_fp = FirstPaintRecorder()
        with self.wb.store.read_transaction() as db:
            correlate_database_stages(db, mid1, recorder=rec_fp)
        rec_fp.record_action(mid1, "q-synth", 1, 1, at_ms=10.0, manual=True)
        rec_fp.observe_card(mid1, "q-synth", 1, 1, rendered=True, window_focused=True, in_viewport=True, next_frame_readable=True, at_ms=25.0)
        fp_report = rec_fp.report()
        fp_json = json.dumps(fp_report, ensure_ascii=False)
        for forbidden in (sensitive_title, sensitive_utterance, SYNTHETIC_SECRET, sensitive_url, str(self.root)):
            self.assertNotIn(forbidden, fp_json)

        def collect_keys(obj):
            keys = set()
            if isinstance(obj, dict):
                for k, v in obj.items():
                    keys.add(k)
                    keys |= collect_keys(v)
            elif isinstance(obj, list):
                for item in obj:
                    keys |= collect_keys(item)
            return keys

        self.assertTrue(collect_keys(fp_report).isdisjoint(FORBIDDEN_REPORT_KEYS))

        # Switch to m2, delete m1, restart (recover), verify zero orphan records for m1
        _ = self.wb.snapshot(self.owner, mid2)
        deleted = self.wb.delete_meeting(self.owner, mid1, mid1)
        self.assertTrue(deleted["deleted"])
        self.wb.recover()

        with self.wb.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE meeting=?", (mid1,)).fetchone()[0], 0)
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM records WHERE id=? OR id LIKE ? OR json_extract(data,'$.meeting_id')=?",
                    (mid1, mid1 + ":%", mid1),
                ).fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
