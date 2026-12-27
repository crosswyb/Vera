"""W02 backend verification: wb_schedule_v2 fair scheduler, deduplication promotion, Feishu projections, and ETag."""

import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.artifact_writer import digest
from live.feishu_sync import JOB, SETTING, FeishuSync, _automatic
from live.source_reader import DemoResearcher, validate_result
from live.store import LiveError, encode, uid
from live.workbench import SCHEDULE_V2_KIND
from live.workbench_contracts import (
    Decisions,
    EditQuestion,
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    QuestionAction,
    Utterance,
)
from tests.workbench_search_fixture import create_app
from tools.measure_first_paint import evaluate_t02_7_regression, nearest_rank_percentile


class _SyntheticFeishuCLI:
    def __init__(self):
        self.created = []
        self.sent = []

    def status(self, verify=True):
        return {
            "available": True,
            "version": "1.0.100",
            "configured": True,
            "connected": True,
            "account_key": "synthetic-feishu-acct",
            "account_name": "合成飞书账号",
            "message": "已连接",
        }

    def validate_folder(self, value):
        return {"token": value or "fldcnSynthetic", "name": "合成归档目录"}

    def validate_chat(self, chat_id):
        return {"id": chat_id, "name": "合成同步群"}

    def search_chats(self, query):
        return [self.validate_chat("oc_synthetic_group_01")]

    def create_document(self, folder_token, title, markdown):
        self.created.append((folder_token, title, markdown))
        doc_id = f"SynthDoc{len(self.created):02d}AbCdEf123"
        return {"document_id": doc_id, "url": f"https://example.feishu.cn/docx/{doc_id}"}

    def send_message(self, chat_id, text, idempotency_key):
        self.sent.append((chat_id, text, idempotency_key))
        return {"message_id": f"om_synth_{len(self.sent):02d}"}


class W02SchedulerAndFeishuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "workspace.sqlite3"
        self.feishu_cli = _SyntheticFeishuCLI()
        self.app = self._make_app()
        self.client = self.app.test_client()
        self.wb = self.app.extensions["workbench"]
        seeded = self.wb.store.seed(title="合成调度与飞书项目", fixture=True)
        self.project_id = seeded["project_id"]
        self.members_raw = seeded["members"]
        self.owner = self.wb.store.authenticate(self.members_raw[0]["token"])
        self.member = self.wb.store.authenticate(self.members_raw[1]["token"])
        self.agent = self.wb.store.authenticate(self.members_raw[-1]["token"])
        self.owner_headers = {"Authorization": "Bearer " + self.members_raw[0]["token"]}
        self.member_headers = {"Authorization": "Bearer " + self.members_raw[1]["token"]}

    def _make_app(self, extra_caps=None):
        caps = {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0}
        if extra_caps:
            caps.update(extra_caps)
        return create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
                "WORKBENCH_FEISHU_CLIENT": self.feishu_cli,
                "WORKBENCH_CAPABILITIES": caps,
            },
        )

    def _add_second_owner(self, *, project_id=None, enabled=True, role="owner"):
        token = "fixture-second-owner-" + uid("tok")
        member_id = uid("member")
        record = {
            "id": member_id,
            "name": "第二主持人",
            "role": role,
            "project_id": project_id or self.project_id,
            "enabled": enabled,
        }
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "member", member_id, record)
            self.wb.store._put(db, "credential", hashlib.sha256(token.encode()).hexdigest(), {"member_id": member_id})
        return record, token

    def _put_question(self, mid: str, *, qid: str | None = None, state="queued", origin="coordinator",
                      request_kind="inferred", initial_request_kind="inferred", defer_research=False,
                      manual_requested=False, priority=0, created_at=None, public_query="synthetic query",
                      title=None, source_refs=None, evidence_need="public"):
        now = time.time() if created_at is None else created_at
        qid = qid or uid("question")
        q = {
            "id": qid,
            "meeting_id": mid,
            "project_id": self.project_id,
            "title": title or f"合成查证题-{qid}",
            "original_title": title or f"合成查证题-{qid}",
            "detection_context": "meeting",
            "version": 1,
            "generation": 1,
            "state": state,
            "stage": "等待研究",
            "origin": origin,
            "manual_requested": manual_requested,
            "request_kind": request_kind,
            "defer_research": defer_research,
            "evidence_need": evidence_need,
            "source_refs": source_refs if source_refs is not None else [],
            "public_query": public_query,
            "public_query_origin": "owner" if origin == "manual" and public_query else ("model" if public_query else ""),
            "priority": priority,
            "created_at": now,
            "updated_at": now,
            "basis_stale": False,
            "history": [],
            "result": None,
            "artifact_id": None,
        }
        if initial_request_kind is not None:
            q["initial_request_kind"] = initial_request_kind
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_question", qid, q)
        return q

    def _get_schedule_v2(self):
        with self.wb.store.read_transaction() as db:
            row = db.execute(
                "SELECT data FROM records WHERE kind=? AND id=?",
                (SCHEDULE_V2_KIND, self.project_id),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def _set_schedule_v2(self, rt_p1: int, bg_p1: int, rt_auto: int, *, boot_id: str | None = None):
        payload = {
            "boot_id": self.wb.boot_id if boot_id is None else boot_id,
            "realtime_p1_streak": rt_p1,
            "bg_p1_streak": bg_p1,
            "realtime_auto_streak": rt_auto,
        }
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, SCHEDULE_V2_KIND, self.project_id, payload)

    def _complete_work(self, work):
        res = DemoResearcher().run({**work["meeting"], "mode": "demo"}, work["question"], lambda _: None)
        return self.wb.finish(self.agent, work, res)

    def test_t02_3_fair_scheduler_streaks_p0_aging_concurrency_and_rollback(self):
        rt_mid = self.wb.create(self.owner, NewMeeting(title="实时合成会", data_scope="synthetic", input_kind="live"))["id"]
        bg_mid = self.wb.create(self.owner, NewMeeting(title="后台导入合成会", data_scope="synthetic", input_kind="audio_file"))["id"]
        real_blocked_mid = self.wb.create(
            self.owner,
            NewMeeting(title="权限阻塞合成会", data_scope="real", permissions=MeetingPermissions(model=False, search=False)),
        )["id"]

        base_now = 1_800_000_000.0
        self._set_schedule_v2(3, 3, 3)

        # Put 119s and 120s P2s, P1s in realtime and background, plus blocked & runnable P0s
        q_p0_blocked = self._put_question(
            real_blocked_mid, qid="q-p0-blocked", origin="manual", request_kind="explicit",
            manual_requested=True, priority=2, created_at=base_now - 50,
        )
        q_p0_high = self._put_question(
            rt_mid, qid="q-p0-prio1", request_kind="inferred", manual_requested=False,
            priority=1, created_at=base_now - 10,
        )
        q_p0_manual = self._put_question(
            bg_mid, qid="q-p0-manual", origin="manual", request_kind="explicit",
            manual_requested=True, priority=0, created_at=base_now - 40,
        )
        q_bg_119 = self._put_question(bg_mid, qid="q-bg-p2-119", request_kind="inferred", created_at=base_now - 119)
        q_bg_120 = self._put_question(bg_mid, qid="q-bg-p2-120", request_kind="inferred", created_at=base_now - 120)
        q_bg_p1 = self._put_question(bg_mid, qid="q-bg-p1-fresh", request_kind="explicit", created_at=base_now - 20)
        q_rt_119 = self._put_question(rt_mid, qid="q-rt-p2-119", request_kind="inferred", created_at=base_now - 119)
        q_rt_120 = self._put_question(rt_mid, qid="q-rt-p2-120", request_kind="inferred", created_at=base_now - 120)
        q_rt_p1 = self._put_question(rt_mid, qid="q-rt-p1-fresh", request_kind="explicit", created_at=base_now - 15)

        with patch("live.workbench.time.time", return_value=base_now):
            # 1. Blocked P0 gets block reason recorded; runnable P0 with higher priority (1 > 0) runs first; streaks stay (3,3,3)
            c1 = self.wb.claim(self.agent)
            self.assertEqual(c1["question"]["id"], q_p0_high["id"])
            with self.wb.store.read_transaction() as db:
                blocked_stored = self.wb.store._get(db, "wb_question", q_p0_blocked["id"])
            self.assertIn("尚未批准", blocked_stored["stage"])
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 3, "bg_p1_streak": 3, "realtime_auto_streak": 3},
            )

            # 2. Second runnable P0 takes slot 2; streaks still stay (3,3,3); slot 3 returns None (max concurrency 2, no preemption)
            c2 = self.wb.claim(self.agent)
            self.assertEqual(c2["question"]["id"], q_p0_manual["id"])
            self.assertIsNone(self.wb.claim(self.agent))
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 3, "bg_p1_streak": 3, "realtime_auto_streak": 3},
            )

        self._complete_work(c1)
        self._complete_work(c2)

        # 3. Transaction failure rolls back both question running state and streak update!
        with patch("live.workbench.time.time", return_value=base_now), \
             patch.object(self.wb, "_discussion_context", side_effect=RuntimeError("injected tx failure")):
            with self.assertRaises(RuntimeError):
                self.wb.claim(self.agent)
        self.assertEqual(
            self._get_schedule_v2(),
            {"boot_id": self.wb.boot_id, "realtime_p1_streak": 3, "bg_p1_streak": 3, "realtime_auto_streak": 3},
        )
        with self.wb.store.read_transaction() as db:
            self.assertEqual(self.wb.store._get(db, "wb_question", q_bg_120["id"])["state"], "queued")

        # 4. No runnable P0 left; realtime_auto_streak == 3 and q_bg_120 waited >= 120s (q_bg_119 is only 119s):
        #    Picks q_bg_120 (background P2), clearing realtime_auto_streak -> 0 and bg_p1_streak -> 0, keeping realtime_p1_streak == 3!
        with patch("live.workbench.time.time", return_value=base_now):
            c_bg = self.wb.claim(self.agent)
            self.assertEqual(c_bg["question"]["id"], q_bg_120["id"])
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 3, "bg_p1_streak": 0, "realtime_auto_streak": 0},
            )

            # 5. While c_bg (background) is running AND realtime meeting is open, background automatic CANNOT take slot 2!
            #    Even if we temporarily remove realtime items or check next claim:
            #    With realtime items present and realtime_p1_streak == 3, q_rt_120 (120s P2) runs ahead of q_rt_p1 and q_rt_119!
            c_rt_aged = self.wb.claim(self.agent)
            self.assertEqual(c_rt_aged["question"]["id"], q_rt_120["id"])
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 0, "bg_p1_streak": 0, "realtime_auto_streak": 1},
            )

        # Complete realtime slot, keep c_bg running -> verify background automatic cannot take slot 2 while realtime meeting is open!
        self._complete_work(c_rt_aged)
        with patch("live.workbench.time.time", return_value=base_now):
            # Next realtime automatic: realtime_p1_streak == 0 -> q_rt_p1 runs ahead of q_rt_119!
            c_rt_p1 = self.wb.claim(self.agent)
            self.assertEqual(c_rt_p1["question"]["id"], q_rt_p1["id"])
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 1, "bg_p1_streak": 0, "realtime_auto_streak": 2},
            )
        self._complete_work(c_rt_p1)

        # Now drain q_rt_119 so realtime queue is empty while realtime meeting is STILL open and c_bg is STILL running:
        with patch("live.workbench.time.time", return_value=base_now):
            # No P1 left in realtime -> takes q_rt_119 (P2), resetting realtime_p1_streak -> 0, realtime_auto_streak -> 3
            c_rt_119 = self.wb.claim(self.agent)
            self.assertEqual(c_rt_119["question"]["id"], q_rt_119["id"])
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 0, "bg_p1_streak": 0, "realtime_auto_streak": 3},
            )
        self._complete_work(c_rt_119)

        # Now realtime queue is empty, realtime meeting is active & unpaused, and c_bg occupies 1 background slot:
        # Background automatic (q_bg_p1, q_bg_119) MUST NOT steal the 2nd slot!
        with patch("live.workbench.time.time", return_value=base_now):
            self.assertIsNone(self.wb.claim(self.agent))

        # Verify 119s P2 does NOT jump ahead of P1 even when streak == 3:
        self._complete_work(c_bg)
        self._set_schedule_v2(0, 3, 0)
        with patch("live.workbench.time.time", return_value=base_now):
            # q_bg_119 is only 119s (< 120s), so q_bg_p1 still goes first!
            c_bg_p1 = self.wb.claim(self.agent)
            self.assertEqual(c_bg_p1["question"]["id"], q_bg_p1["id"])
            self.assertEqual(q_bg_119["id"], "q-bg-p2-119")

    def test_t02_4_and_t02_8_dedup_branches_same_refs_persistence_and_question_actions(self):
        mid = self.wb.create(self.owner, NewMeeting(title="去重升格与动作合成会", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-1", text="讨论架构规范第 4.1 节的核验口径。"))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-2", text="继续确认架构规范第 4.1 节的核验口径。"))
        w_mid = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, w_mid, Decisions(actions=[]))

        with self.wb.store.read_transaction() as db:
            segs = self.wb._final_utterances(db, self.wb.store._get(db, "wb_meeting", mid))
        ref1 = {"segment_id": segs[0]["id"], "revision": segs[0]["revision"]}
        ref2 = {"segment_id": segs[1]["id"], "revision": segs[1]["revision"]}

        # Matrix across BOTH dedup branches:
        # - branch "exact": _new_question exact title match (workbench.py:3585)
        # - branch "near": _find_recent_duplicate_question >=8 bigrams overlap within 60s (workbench.py:3561)
        base_title = "RFC 9110 第 9.3 节公开标准缓存校验字段定义是什么"
        near_title = "RFC 9110 第 9.3 节公开标准缓存校验规则与字段定义是什么"

        cases = [
            ("inferred_promoted", "inferred", "inferred", True, False, "queued", True, "explicit", "inferred"),
            ("explicit_deferred_promoted", "explicit", "explicit", True, False, "queued", True, "explicit", "explicit"),
            ("incoming_still_deferred", "inferred", "inferred", True, True, "queued", False, "inferred", "inferred"),
            ("missing_initial_kind", "inferred", None, True, False, "queued", True, "explicit", None),
            ("running_not_promoted", "inferred", "inferred", False, False, "running", False, "inferred", "inferred"),
            ("completed_not_promoted", "inferred", "inferred", False, False, "completed", False, "inferred", "inferred"),
        ]

        for branch in ("exact", "near"):
            for name, req_kind, init_kind, init_defer, incoming_defer, state, expect_promoted, exp_req, exp_init in cases:
                with self.subTest(branch=branch, case=name):
                    sub_mid = self.wb.create(self.owner, NewMeeting(title=f"子场-{branch}-{name}", data_scope="synthetic"))["id"]
                    self.wb.utterance(self.owner, sub_mid, Utterance(segment_id="u1", text="第一句合成测试发言内容。"))
                    w_init = self.wb.coordinator_work(self.agent)
                    self.assertEqual(w_init["meeting"]["id"], sub_mid)
                    seg_u1 = w_init["segments"][-1]
                    same_ref = [{"segment_id": seg_u1["id"], "revision": seg_u1["revision"]}]
                    self.wb.commit_decisions(self.agent, w_init, Decisions(actions=[]))

                    q = self._put_question(
                        sub_mid,
                        state=state,
                        origin="coordinator",
                        request_kind=req_kind,
                        initial_request_kind=init_kind,
                        defer_research=init_defer,
                        public_query="arch spec 4.1",
                        title=base_title,
                        source_refs=same_ref,
                    )
                    # Add a second utterance so coordinator gets a new batch, while citing SAME ref or new+same ref
                    # Wait: commit_decisions requires at least one ref in new_evidence; to test _mention_question returning 0,
                    # set last_mention_refs equal to the incoming refs!
                    self.wb.utterance(self.owner, sub_mid, Utterance(segment_id="u2", text="第二句跟进发言内容。"))
                    w_next = self.wb.coordinator_work(self.agent)
                    self.assertEqual(w_next["meeting"]["id"], sub_mid)
                    seg_u2 = w_next["segments"][-1]
                    incoming_refs = [{"segment_id": seg_u2["id"], "revision": seg_u2["revision"]}]
                    with self.wb.store.transaction() as db:
                        stored_q = self.wb.store._get(db, "wb_question", q["id"])
                        stored_q["last_mention_refs"] = incoming_refs
                        self.wb.store._put(db, "wb_question", q["id"], stored_q)

                    incoming_title = base_title if branch == "exact" else near_title
                    self.wb.commit_decisions(
                        self.agent,
                        w_next,
                        Decisions.model_validate({
                            "actions": [{
                                "kind": "create_question",
                                "title": incoming_title,
                                "public_query": "arch spec 4.1",
                                "evidence_need": "public",
                                "defer_research": incoming_defer,
                                "source_refs": incoming_refs,
                            }]
                        }),
                    )

                    with self.wb.store.read_transaction() as db:
                        after = self.wb.store._get(db, "wb_question", q["id"])
                        mentioned_events = db.execute(
                            "SELECT COUNT(*) FROM events WHERE meeting=? AND data->>'$.type'='question.mentioned'",
                            (sub_mid,),
                        ).fetchone()[0]

                    # Because last_mention_refs == incoming_refs and evidence_need/query unchanged, _mention_question returned 0!
                    self.assertEqual(mentioned_events, 0)
                    self.assertEqual(after["request_kind"], exp_req)
                    self.assertEqual(after.get("initial_request_kind"), exp_init)
                    if exp_init is None:
                        self.assertNotIn("initial_request_kind", after)
                    if expect_promoted:
                        self.assertFalse(after["defer_research"])
                        self.assertTrue(after.get("feishu_review_required"))
                    else:
                        self.assertEqual(bool(after.get("defer_research")), init_defer)
                    self.assertFalse(_automatic(after))

        # Action & Edit rules (T02.8 + P2-3): prioritize clears defer_research when runnable and marks feishu_review_required; cancel keeps defer_research
        q_def = self._put_question(
            mid, origin="coordinator", request_kind="explicit", initial_request_kind="explicit",
            defer_research=True, state="queued", source_refs=[ref1],
        )
        # Prioritize valid runnable UNSTARTED -> priority=1, clears defer_research, sets feishu_review_required=True, still not _automatic!
        p_res = self.wb.action(self.owner, q_def["id"], QuestionAction(action="prioritize", expected_version=1))
        self.assertEqual(p_res["priority"], 1)
        self.assertFalse(p_res["defer_research"])
        self.assertTrue(p_res["feishu_review_required"])
        self.assertFalse(_automatic(p_res))

        # Cancel does NOT clear defer_research
        q_cancel_def = self._put_question(
            mid, origin="coordinator", request_kind="explicit", initial_request_kind="explicit",
            defer_research=True, state="queued", source_refs=[ref1],
        )
        c_res = self.wb.action(self.owner, q_cancel_def["id"], QuestionAction(action="cancel", expected_version=1))
        self.assertEqual(c_res["state"], "cancelled")
        self.assertTrue(c_res["defer_research"])

        # Prioritize on terminal / running / stale basis -> 409 with write_status="not_applied"
        for bad_state in ("running", "completed", "insufficient", "failed", "cancelled", "paused", "outcome_unknown"):
            q_bad = self._put_question(mid, state=bad_state, source_refs=[ref1])
            with self.assertRaises(LiveError) as ctx:
                self.wb.action(self.owner, q_bad["id"], QuestionAction(action="prioritize", expected_version=1))
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.details.get("write_status"), "not_applied")

        q_stale = self._put_question(mid, state="queued", source_refs=[{"segment_id": ref1["segment_id"], "revision": 99}])
        with self.assertRaises(LiveError) as ctx_stale:
            self.wb.action(self.owner, q_stale["id"], QuestionAction(action="prioritize", expected_version=1))
        self.assertEqual(ctx_stale.exception.status, 409)

        # Retry clears defer_research and preserves feishu_review_required
        q_retry = self._put_question(
            mid, origin="coordinator", request_kind="explicit", initial_request_kind="explicit",
            defer_research=True, state="failed", source_refs=[ref1],
        )
        r_res = self.wb.action(self.owner, q_retry["id"], QuestionAction(action="retry", expected_version=1))
        self.assertEqual(r_res["state"], "queued")
        self.assertFalse(r_res["defer_research"])
        self.assertTrue(r_res["feishu_review_required"])
        self.assertFalse(_automatic(r_res))

        # Approve clears defer_research and preserves feishu_review_required
        q_cand = self._put_question(
            mid, origin="coordinator", request_kind="inferred", initial_request_kind="inferred",
            defer_research=True, state="candidate", source_refs=[ref2],
        )
        a_res = self.wb.action(self.owner, q_cand["id"], QuestionAction(action="approve", expected_version=1))
        self.assertEqual(a_res["state"], "queued")
        self.assertFalse(a_res["defer_research"])
        self.assertTrue(a_res["feishu_review_required"])
        self.assertFalse(_automatic(a_res))

        # Edit clears defer_research when entering queued, but keeps defer_research if stuck in needs_query until approved with query
        q_edit = self._put_question(
            mid, origin="manual", request_kind="explicit", initial_request_kind="explicit",
            defer_research=True, state="queued", source_refs=[ref1],
        )
        e_res = self.wb.edit(self.owner, q_edit["id"], EditQuestion(expected_version=1, title="修改后标题", public_query="updated query"))
        self.assertEqual(e_res["version"], 2)
        self.assertFalse(e_res["defer_research"])
        self.assertTrue(e_res["feishu_review_required"])
        self.assertFalse(_automatic(e_res))

        real_no_auto = self.wb.create(
            self.owner,
            NewMeeting(title="需检索词合成会", data_scope="real", permissions=MeetingPermissions(model=False, search=False, auto_search=False)),
        )["id"]
        q_nq = self._put_question(
            real_no_auto, origin="coordinator", request_kind="explicit", initial_request_kind="explicit",
            defer_research=True, state="needs_query", public_query="", source_refs=[],
        )
        edited_nq = self.wb.edit(self.owner, q_nq["id"], EditQuestion(expected_version=1, title="RFC 9110 公开条款是什么", public_query=""))
        self.assertEqual(edited_nq["state"], "needs_query")
        self.assertTrue(edited_nq["defer_research"])
        approved_nq = self.wb.action(self.owner, q_nq["id"], QuestionAction(action="approve", expected_version=2, public_query="rfc 9110"))
        self.assertEqual(approved_nq["state"], "queued")
        self.assertFalse(approved_nq["defer_research"])
        self.assertTrue(approved_nq["feishu_review_required"])

    def test_t02_5_and_t02_8_feishu_auth_matrix_cross_page_projection_single_read_and_etag(self):
        # Non-owner never receives feishu_needs_confirmation or feishu_pending_*
        member_home = self.wb.home(self.member)
        self.assertNotIn("feishu_needs_confirmation", member_home)
        self.assertNotIn("topics_enabled", member_home["capabilities"])
        self.assertNotIn("topic_ask_enabled", member_home["capabilities"])

        owner_home_init = self.wb.home(self.owner)
        self.assertEqual(
            owner_home_init["feishu_needs_confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )
        self.assertIs(owner_home_init["capabilities"]["topics_enabled"], False)
        self.assertIs(owner_home_init["capabilities"]["topic_ask_enabled"], False)

        # Configure valid Feishu for owner 1
        sync: FeishuSync = self.wb.feishu_sync
        cfg = sync.save(self.owner, {"revision": 0, "enabled": True, "folder": "fldcnValid", "chat_id": "oc_synthetic_group_01"})
        self.assertTrue(cfg["enabled"])
        self.assertEqual(
            self.wb.home(self.owner)["feishu_needs_confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )

        # Positive loopback: automatic explicit manual card delivers once
        mid = self.wb.create(self.owner, NewMeeting(title="飞书投影与权限合成会", data_scope="synthetic"))["id"]
        self.wb.question(self.owner, mid, NewQuestion(title="阳性直发题", public_query="positive auto"))
        w_pos = self.wb.claim(self.agent)
        self._complete_work(w_pos)
        self.assertTrue(sync.process_one())  # document
        self.assertTrue(sync.process_one())  # message
        self.assertFalse(sync.process_one())
        self.assertEqual(len(self.feishu_cli.created), 1)
        self.assertEqual(len(self.feishu_cli.sent), 1)

        # Active second owner in same project: original auto-delivery still works, second owner sees self_needs_confirmation
        owner2, _ = self._add_second_owner()
        self.assertEqual(
            self.wb.home(owner2)["feishu_needs_confirmation"],
            {"status": "self_needs_confirmation", "self_needs_confirmation": True, "system_cannot_send": False},
        )
        self.wb.question(owner2, mid, NewQuestion(title="另一有效主持人期间直发题", public_query="second owner auto"))
        self._complete_work(self.wb.claim(self.agent))
        self.assertTrue(sync.process_one())
        self.assertTrue(sync.process_one())
        self.assertEqual(len(self.feishu_cli.created), 2)

        # Test all 4 invalid authorization mutations -> system_cannot_send & auto-send == 0
        saved_valid_settings = sync.settings(self.owner)
        disabled_owner, _ = self._add_second_owner(enabled=False)
        cross_proj_owner, _ = self._add_second_owner(project_id="other-synthetic-project")
        demoted_member, _ = self._add_second_owner(role="member")

        invalid_mutations = [
            ("missing_authorizer", {**saved_valid_settings, "authorized_by": "nonexistent-member"}),
            ("disabled_authorizer", {**saved_valid_settings, "authorized_by": disabled_owner["id"]}),
            ("cross_project_authorizer", {**saved_valid_settings, "authorized_by": cross_proj_owner["id"]}),
            ("non_owner_authorizer", {**saved_valid_settings, "authorized_by": demoted_member["id"]}),
        ]
        before_created_count = len(self.feishu_cli.created)
        for label, bad_settings in invalid_mutations:
            with self.subTest(auth_case=label):
                with self.wb.store.transaction() as db:
                    self.wb.store._put(db, SETTING, self.project_id, bad_settings)
                self.assertEqual(
                    self.wb.home(self.owner)["feishu_needs_confirmation"],
                    {"status": "system_cannot_send", "self_needs_confirmation": False, "system_cannot_send": True},
                )
                self.wb.question(self.owner, mid, NewQuestion(title=f"阻断验证-{label}", public_query="blocked auto"))
                self._complete_work(self.wb.claim(self.agent))
                self.assertFalse(sync.process_one())
                self.assertEqual(len(self.feishu_cli.created), before_created_count)

        # Restore valid settings for cross-page awaiting projection & preview=True parity (T02.5 + T02.8)
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, SETTING, self.project_id, saved_valid_settings)

        # Build a real-scope meeting with 25 awaiting review jobs (spanning 2 pages of 20) to verify:
        # 1) cross-page completeness (all 25 projected),
        # 2) previewed-unconfirmed still projected,
        # 3) stale version excluded,
        # 4) normal meeting end (generation + 1) still projected,
        # 5) full-meeting final segments read AT MOST ONCE per snapshot,
        # 6) exact parity with single-job sync._payload(db, job, preview=True).
        real_mid = self.wb.create(self.owner, NewMeeting(title="真实范围跨页待审会", data_scope="real"))["id"]
        self.wb.utterance(self.owner, real_mid, Utterance(segment_id="rseg1", text="请核对 HTTP 9110 规范公开章节定义。"))
        with self.wb.store.read_transaction() as db:
            rseg = self.wb._final_utterances(db, self.wb.store._get(db, "wb_meeting", real_mid))[0]
        rref = [{"segment_id": rseg["id"], "revision": rseg["revision"]}]

        public_result = validate_result({
            "answer": "HTTP 9110 定义了核心语义。",
            "evidence_status": "supported",
            "sources": [{
                "id": "src-1",
                "title": "RFC 9110",
                "url": "https://www.rfc-editor.org/rfc/rfc9110",
                "text": "HTTP Semantics specification.",
                "read_status": "read",
                "content_hash": digest("HTTP Semantics specification."),
            }],
            "claims": [{"text": "HTTP 9110 定义语义。", "source_id": "src-1", "quote": "HTTP Semantics specification."}],
            "uncertainty": [],
            "brief": {
                "short_answer": "RFC 9110 定义了 HTTP 语义。",
                "key_points": [{"text": "定义核心语义。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "仅限公开标准文本。",
            },
        })

        created_qids = []
        with self.wb.store.transaction() as db:
            m_real = self.wb.store._get(db, "wb_meeting", real_mid)
            for idx in range(25):
                qid = f"q-review-{idx:02d}"
                did = f"doc-review-{idx:02d}"
                body_md = f"# 合成报告 {idx}\n\nRFC 9110 摘要。\n"
                q_obj = {
                    "id": qid,
                    "meeting_id": real_mid,
                    "project_id": self.project_id,
                    "title": f"HTTP 9110 公开条款 {idx:02d}",
                    "original_title": f"HTTP 9110 公开条款 {idx:02d}",
                    "detection_context": "meeting",
                    "answer_context": "no_memory",
                    "evidence_need": "public",
                    "version": 1,
                    "generation": 1,
                    "state": "completed",
                    "stage": "已保存",
                    "origin": "coordinator",
                    "manual_requested": False,
                    "request_kind": "inferred",
                    "initial_request_kind": "inferred",
                    "defer_research": False,
                    "source_refs": rref,
                    "anchor_ref": rref[0],
                    "public_query": "RFC 9110 HTTP semantics",
                    "public_query_origin": "model",
                    "priority": 0,
                    "created_at": 1_800_000_000.0 + idx,
                    "updated_at": 1_800_000_000.0 + idx,
                    "basis_stale": False,
                    "history": [],
                    "result": public_result,
                    "artifact_id": did,
                }
                d_obj = {
                    "id": did,
                    "meeting_id": real_mid,
                    "question_id": qid,
                    "question_version": 1,
                    "question_generation": 1,
                    "meeting_generation": m_real["generation"],
                    "path": m_real["directory"] + f"/doc-{idx:02d}.md",
                    "state": "saved",
                    "basis_stale": False,
                    "content": body_md,
                    "hash": digest(body_md),
                    "created_at": 1_800_000_000.0 + idx,
                }
                self.wb.store._put(db, "wb_question", qid, q_obj)
                self.wb.store._put(db, "wb_document", did, d_obj)
                sync.enqueue_saved(db, m_real, q_obj, d_obj)
                created_qids.append(qid)

        # Verify pending() pagination indeed spans 2 pages (20 + 5)
        page1 = sync.pending(self.owner, 0)
        page2 = sync.pending(self.owner, 20)
        self.assertTrue(page1["more"])
        self.assertEqual(len(page1["items"]), 20)
        self.assertFalse(page2["more"])
        self.assertEqual(len(page2["items"]), 5)

        # Preview one job WITHOUT confirming ("预览未确认"), and bump another question's version to stale ("过时版本")
        previewed_job_id = page1["items"][0]["id"]
        _ = sync.review(self.owner, previewed_job_id)
        stale_qid = created_qids[-1]
        with self.wb.store.transaction() as db:
            sq = self.wb.store._get(db, "wb_question", stale_qid)
            sq["version"] = 2
            self.wb.store._put(db, "wb_question", stale_qid, sq)

        # Spy on SQLite full-segment queries inside snapshot()
        segment_full_scans = []

        def trace_sql(statement: str):
            norm = " ".join(statement.split())
            if "FROM wb_segment_meta AS sm JOIN records AS s ON s.kind='wb_segment'" in norm:
                segment_full_scans.append(norm)

        with self.wb.store.read_transaction() as probe_db:
            probe_db.set_trace_callback(trace_sql)
        try:
            segment_full_scans.clear()
            snap_active = self.wb.snapshot(self.owner, real_mid, include_document_content=False)
            self.assertLessEqual(len(segment_full_scans), 1, f"Expected <=1 full segment scan, got {len(segment_full_scans)}")
        finally:
            with self.wb.store.read_transaction() as probe_db:
                probe_db.set_trace_callback(None)

        self.assertEqual(snap_active["feishu_pending_status"], "ok")
        self.assertEqual(len(snap_active["feishu_pending_by_question"]), 24)
        self.assertNotIn(stale_qid, snap_active["feishu_pending_by_question"])

        # Non-owner snapshot omits Feishu fields and runs zero wb_feishu_job queries
        feishu_job_queries = []
        with self.wb.store.read_transaction() as probe_db:
            probe_db.set_trace_callback(lambda sql: feishu_job_queries.append(sql) if "wb_feishu_job" in sql else None)
        try:
            feishu_job_queries.clear()
            member_snap = self.wb.snapshot(self.member, real_mid, include_document_content=False)
            self.assertEqual(feishu_job_queries, [])
        finally:
            with self.wb.store.read_transaction() as probe_db:
                probe_db.set_trace_callback(None)
        self.assertNotIn("feishu_pending_status", member_snap)
        self.assertNotIn("feishu_pending_by_question", member_snap)

        # End meeting normally (bumps meeting generation by +1): all 24 jobs remain valid & match _payload(preview=True)!
        self.wb.control(self.owner, real_mid, "end")
        snap_ended = self.wb.snapshot(self.owner, real_mid, include_document_content=False)
        self.assertEqual(snap_ended["feishu_pending_status"], "ok")
        self.assertEqual(len(snap_ended["feishu_pending_by_question"]), 24)

        with self.wb.store.read_transaction() as db:
            all_jobs = [
                json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?",
                    (JOB, real_mid),
                )
            ]
            expected_by_q = {}
            for job in all_jobs:
                if job["state"] in {"awaiting", "unknown"} and sync._payload(db, job, preview=True):
                    expected_by_q.setdefault(job["question_id"], set()).add(job["id"])
        actual_by_q = {
            qid: {item["job_id"] for item in items}
            for qid, items in snap_ended["feishu_pending_by_question"].items()
        }
        self.assertEqual(actual_by_q, expected_by_q)

        # Read failure -> feishu_pending_status="unknown", never silently empty "ok"
        with patch("live.workbench.project_meeting_pending", side_effect=sqlite3.OperationalError("synthetic read fault")):
            snap_err = self.wb.snapshot(self.owner, real_mid, include_document_content=False)
        self.assertEqual(snap_err["feishu_pending_status"], "unknown")
        self.assertEqual(snap_err["feishu_pending_by_question"], {})

        # Settings change invalidates old awaiting jobs -> feishu_pending_status="ok", empty dict {}
        sync.save(self.owner, {"revision": saved_valid_settings["revision"], "enabled": False})
        snap_disabled = self.wb.snapshot(self.owner, real_mid, include_document_content=False)
        self.assertEqual(snap_disabled["feishu_pending_status"], "ok")
        self.assertEqual(snap_disabled["feishu_pending_by_question"], {})

        # ETag checks: 304 when unchanged; 200 on write, capability toggle, or process restart (new boot_id)!
        r1 = self.client.get(f"/live/v2/meetings/{real_mid}/snapshot", headers=self.owner_headers)
        self.assertEqual(r1.status_code, 200)
        etag1 = r1.headers["ETag"]
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{real_mid}/snapshot",
                headers={**self.owner_headers, "If-None-Match": etag1},
            ).status_code,
            304,
        )

        # Transient read fault yielding feishu_pending_status="unknown" MUST omit ETag,
        # and after the fault clears, even a request presenting the pre-fault ETag MUST return 200 "ok" (never stuck in 304)!
        with patch("live.workbench.project_meeting_pending", side_effect=sqlite3.OperationalError("transient lock")):
            r_unknown = self.client.get(f"/live/v2/meetings/{real_mid}/snapshot", headers=self.owner_headers)
        self.assertEqual(r_unknown.status_code, 200)
        self.assertEqual(r_unknown.json["feishu_pending_status"], "unknown")
        self.assertNotIn("ETag", r_unknown.headers)

        r_recovered = self.client.get(
            f"/live/v2/meetings/{real_mid}/snapshot",
            headers={**self.owner_headers, "If-None-Match": etag1},
        )
        self.assertEqual(r_recovered.status_code, 200)
        self.assertEqual(r_recovered.json["feishu_pending_status"], "ok")
        self.assertIn("ETag", r_recovered.headers)
        etag1 = r_recovered.headers["ETag"]

        # Transient sqlite3.OperationalError on /live/v2/home (including when Feishu was never enabled!)
        # MUST propagate as 500 (no ETag, never fabricating 200 system_cannot_send),
        # whereas deterministic malformed settings payload in records DOES report system_cannot_send!
        from live.feishu_sync import project_home_confirmation

        class _LockedDB:
            @staticmethod
            def execute(*_args):
                raise sqlite3.OperationalError("database is locked")

        with self.assertRaises(sqlite3.OperationalError):
            project_home_confirmation(_LockedDB(), self.owner)

        with patch("live.workbench.project_home_confirmation", side_effect=sqlite3.OperationalError("transient home lock")):
            r_home_disabled_err = self.client.get("/live/v2/home", headers=self.owner_headers)
        self.assertEqual(r_home_disabled_err.status_code, 500)
        self.assertNotIn("ETag", r_home_disabled_err.headers)

        with patch("live.feishu_sync._authorized", side_effect=sqlite3.OperationalError("transient home lock")):
            with self.wb.store.transaction() as db:
                self.wb.store._put(db, SETTING, self.project_id, {**saved_valid_settings, "enabled": True})
            r_home_err = self.client.get("/live/v2/home", headers=self.owner_headers)
        self.assertEqual(r_home_err.status_code, 500)
        self.assertNotIn("ETag", r_home_err.headers)

        with self.wb.store.transaction() as db:
            db.execute(
                "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                (SETTING, self.project_id, "[]"),
            )
        r_home_corrupt = self.client.get("/live/v2/home", headers=self.owner_headers)
        self.assertEqual(r_home_corrupt.status_code, 200)
        self.assertEqual(
            r_home_corrupt.json["feishu_needs_confirmation"],
            {"status": "system_cannot_send", "self_needs_confirmation": False, "system_cannot_send": True},
        )
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, SETTING, self.project_id, {**saved_valid_settings, "enabled": False})
        # Refresh etag1 after settings restoration
        etag1 = self.client.get(f"/live/v2/meetings/{real_mid}/snapshot", headers=self.owner_headers).headers["ETag"]

        # Capability change invalidates ETag without DB write
        self.wb.capabilities["topics_enabled"] = True
        r_cap = self.client.get(
            f"/live/v2/meetings/{real_mid}/snapshot",
            headers={**self.owner_headers, "If-None-Match": etag1},
        )
        self.assertEqual(r_cap.status_code, 200)
        self.assertTrue(r_cap.json["capabilities"]["topics_enabled"])
        self.assertFalse(r_cap.json["capabilities"]["topic_ask_enabled"])

        # Process restart (new app / Workbench instance on same SQLite DB) invalidates old ETag!
        restarted_app = self._make_app()
        restarted_client = restarted_app.test_client()
        for old_etag in (etag1, r_cap.headers["ETag"]):
            r_after_boot = restarted_client.get(
                f"/live/v2/meetings/{real_mid}/snapshot",
                headers={**self.owner_headers, "If-None-Match": old_etag},
            )
            self.assertEqual(r_after_boot.status_code, 200)
            self.assertNotEqual(r_after_boot.headers["ETag"], old_etag)

    def test_t02_6_public_source_verification_rejects_catalog_only_and_preserves_authoritative_citations(self):
        # Verify authoritative original passes while unquoted/catalog-only claims are rejected,
        # and internal memory cards never substitute as public original sources.
        authoritative_source = {
            "id": "auth-1",
            "title": "GB/T 0000-2026 合成规范正文",
            "url": "https://std.synthetic.example.org/gbt-0000-2026",
            "text": "第 5.2 条：离线环境核验周期不得超过 30 天，并保留原始校验摘要。",
            "read_status": "read",
            "content_hash": digest("第 5.2 条：离线环境核验周期不得超过 30 天，并保留原始校验摘要。"),
        }
        catalog_only_source = {
            "id": "cat-1",
            "title": "标准目录索引页",
            "url": "https://catalog.synthetic.example.org/index",
            "text": "目录：第 1 章 总则；第 5 章 离线核验（正文略）。",
            "read_status": "read",
            "content_hash": digest("目录：第 1 章 总则；第 5 章 离线核验（正文略）。"),
        }

        valid = validate_result({
            "answer": "依据第 5.2 条，离线核验周期不超过 30 天。",
            "evidence_status": "supported",
            "sources": [authoritative_source, catalog_only_source],
            "claims": [{
                "text": "离线环境核验周期不得超过 30 天。",
                "source_id": "auth-1",
                "quote": "离线环境核验周期不得超过 30 天",
            }],
            "uncertainty": [],
            "brief": {
                "short_answer": "离线核验周期不超过 30 天。",
                "key_points": [{"text": "周期上限 30 天。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "以正式标准原文为准。",
            },
        })
        self.assertEqual(valid["evidence_status"], "supported")
        self.assertEqual(valid["claims"][0]["source_id"], "auth-1")

        # Claiming 30-day rule from catalog-only page (quote not in catalog text) is rejected!
        with self.assertRaises(ValueError):
            validate_result({
                "answer": "目录宣称周期 30 天。",
                "evidence_status": "supported",
                "sources": [catalog_only_source],
                "claims": [{
                    "text": "周期 30 天。",
                    "source_id": "cat-1",
                    "quote": "离线环境核验周期不得超过 30 天",
                }],
                "uncertainty": [],
                "brief": {
                    "short_answer": "周期 30 天。",
                    "key_points": [{"text": "周期 30 天。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "目录页。",
                },
            })

    def test_t02_7_p95_regression_formula_and_schedule_v2_cold_start_corruption_reset(self):
        # 20 pairs: ceil(0.95 * 20) = 19th ascending item
        baseline = [100.0 + i * 10.0 for i in range(20)]  # 100..290 -> 19th item is 280.0
        self.assertEqual(nearest_rank_percentile(baseline, 95), 280.0)

        # +140ms (+50%) -> delta_ms <= 150ms -> NOT a regression
        ok_abs = evaluate_t02_7_regression(baseline, [x + 140.0 for x in baseline])
        self.assertTrue(ok_abs["passed"])
        self.assertFalse(ok_abs["p95_regressed"])

        # +160ms on 1000ms baseline (+16% <= 20%) -> NOT a regression
        high_base = [1000.0] * 20
        ok_ratio = evaluate_t02_7_regression(high_base, [1160.0] * 20)
        self.assertTrue(ok_ratio["passed"])

        # +160ms on 280ms baseline (+57% > 20% AND 160ms > 150ms) -> REGRESSION!
        regressed = evaluate_t02_7_regression(baseline, [x + 160.0 for x in baseline])
        self.assertFalse(regressed["passed"])
        self.assertTrue(regressed["p95_regressed"])

        # Zero baseline only checks > 150ms absolute threshold
        self.assertTrue(evaluate_t02_7_regression([0.0] * 20, [150.0] * 20)["passed"])
        self.assertFalse(evaluate_t02_7_regression([0.0] * 20, [151.0] * 20)["passed"])

        # Unseen in-viewport manual card fails T02.7 gate even when P95 is fast
        unseen_fail = evaluate_t02_7_regression(baseline, baseline, candidate_in_viewport_unseen=1)
        self.assertFalse(unseen_fail["passed"])

        # Legacy wb_schedule remains untouched and readable across cold start, downgrade-upgrade, and corrupted wb_schedule_v2
        legacy_schedule = {"priority_streak": 2, "realtime_streak": 1}
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_schedule", self.project_id, legacy_schedule)

        mid = self.wb.create(self.owner, NewMeeting(title="冷启动与损坏重置会", data_scope="synthetic"))["id"]
        corrupted_payloads = [
            "null",
            "[]",
            '"corrupted-string"',
            json.dumps({"boot_id": "stale-downgrade-boot-id", "realtime_p1_streak": 3, "bg_p1_streak": 3, "realtime_auto_streak": 3}),
            json.dumps({"boot_id": self.wb.boot_id, "realtime_p1_streak": 9, "bg_p1_streak": 0, "realtime_auto_streak": 0}),
            json.dumps({"boot_id": self.wb.boot_id, "realtime_p1_streak": -1, "bg_p1_streak": 0, "realtime_auto_streak": 0}),
            json.dumps({"boot_id": self.wb.boot_id, "realtime_p1_streak": True, "bg_p1_streak": 0, "realtime_auto_streak": 0}),
            json.dumps({"boot_id": self.wb.boot_id}),
        ]
        for idx, raw_payload in enumerate(corrupted_payloads):
            with self.wb.store.transaction() as db:
                db.execute(
                    "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                    (SCHEDULE_V2_KIND, self.project_id, raw_payload),
                )
            # Claiming a P0 resets corrupted/stale wb_schedule_v2 to (0,0,0) with current boot_id!
            q_p0 = self._put_question(mid, qid=f"q-reset-{idx}", origin="manual", manual_requested=True)
            work = self.wb.claim(self.agent)
            self.assertEqual(work["question"]["id"], q_p0["id"])
            self._complete_work(work)
            self.assertEqual(
                self._get_schedule_v2(),
                {"boot_id": self.wb.boot_id, "realtime_p1_streak": 0, "bg_p1_streak": 0, "realtime_auto_streak": 0},
            )

        with self.wb.store.read_transaction() as db:
            self.assertEqual(self.wb.store._get(db, "wb_schedule", self.project_id), legacy_schedule)

        # Direct malformed-JSON defensive fallback check on _load_schedule_v2
        class _MalformedCursor:
            @staticmethod
            def fetchone():
                return ("{malformed-json",)

        class _MalformedDB:
            @staticmethod
            def execute(*_args):
                return _MalformedCursor()

        reset_sched, needs_write = self.wb._load_schedule_v2(_MalformedDB(), self.project_id)
        self.assertTrue(needs_write)
        self.assertEqual(
            reset_sched,
            {"boot_id": self.wb.boot_id, "realtime_p1_streak": 0, "bg_p1_streak": 0, "realtime_auto_streak": 0},
        )

    def test_concurrent_write_during_snapshot_and_home_omits_etag_and_never_caches_stale_304(self):
        # 1) workbench_snapshot: 0 questions read -> concurrent 1st question inserted before response finishes
        race_mid = self.wb.create(self.owner, NewMeeting(title="并发快照合成会", data_scope="synthetic"))["id"]
        r_seed = self.client.get(f"/live/v2/meetings/{race_mid}/snapshot", headers=self.owner_headers)
        self.assertEqual(r_seed.status_code, 200)
        self.assertEqual(r_seed.json["questions"], [])
        etag_seed = r_seed.headers["ETag"]

        # Advance write_version once without adding questions so client's cached etag_seed enters wb.snapshot()
        self.wb.utterance(self.owner, race_mid, Utterance(segment_id="race-seg-1", text="并发前导合成发言"))

        orig_snapshot = self.wb.snapshot

        def snapshot_then_concurrent_question(*args, **kwargs):
            payload = orig_snapshot(*args, **kwargs)
            self.assertEqual(payload["questions"], [])
            self.wb.question(self.owner, race_mid, NewQuestion(title="并发新增题", public_query="concurrent q1"))
            return payload

        with patch.object(self.wb, "snapshot", side_effect=snapshot_then_concurrent_question):
            r_stale = self.client.get(
                f"/live/v2/meetings/{race_mid}/snapshot",
                headers={**self.owner_headers, "If-None-Match": etag_seed},
            )
        self.assertEqual(r_stale.status_code, 200)
        self.assertEqual(r_stale.json["questions"], [])
        self.assertNotIn("ETag", r_stale.headers)

        # Next poll (both with prior cached If-None-Match and after client cache deletion) MUST return 200 with the 1 question
        for poll_headers in (
            {**self.owner_headers, "If-None-Match": etag_seed},
            self.owner_headers,
        ):
            r_next = self.client.get(f"/live/v2/meetings/{race_mid}/snapshot", headers=poll_headers)
            self.assertEqual(r_next.status_code, 200)
            self.assertEqual([q["title"] for q in r_next.json["questions"]], ["并发新增题"])
            self.assertIn("ETag", r_next.headers)
            self.assertNotEqual(r_next.headers["ETag"], etag_seed)

        etag_fresh = r_next.headers["ETag"]
        self.assertEqual(
            self.client.get(
                f"/live/v2/meetings/{race_mid}/snapshot",
                headers={**self.owner_headers, "If-None-Match": etag_fresh},
            ).status_code,
            304,
        )

        # Ephemeral-only mutation (e.g. model_delta streaming) during wb.snapshot omits ETag
        # rather than stamping new ephem seq on old payload (audio.level intentionally does not bust ETag).
        def snapshot_then_ephemeral_bump(*args, **kwargs):
            payload = orig_snapshot(*args, **kwargs)
            self.wb._bump_ephemeral(race_mid)
            return payload

        self.wb._bump_ephemeral(race_mid)
        with patch.object(self.wb, "snapshot", side_effect=snapshot_then_ephemeral_bump):
            r_ephem_race = self.client.get(
                f"/live/v2/meetings/{race_mid}/snapshot",
                headers={**self.owner_headers, "If-None-Match": etag_fresh},
            )
        self.assertEqual(r_ephem_race.status_code, 200)
        self.assertNotIn("ETag", r_ephem_race.headers)
        r_ephem_after = self.client.get(
            f"/live/v2/meetings/{race_mid}/snapshot",
            headers={**self.owner_headers, "If-None-Match": etag_fresh},
        )
        self.assertEqual(r_ephem_after.status_code, 200)
        self.assertIn("ETag", r_ephem_after.headers)

        # Concurrent meeting deletion after wb.snapshot read omits ETag cleanly without crashing the 200 response
        del_mid = self.wb.create(self.owner, NewMeeting(title="并发删会合成会", data_scope="synthetic"))["id"]

        def snapshot_then_concurrent_delete(*args, **kwargs):
            payload = orig_snapshot(*args, **kwargs)
            self.wb.delete_meeting(self.owner, del_mid, del_mid)
            return payload

        with patch.object(self.wb, "snapshot", side_effect=snapshot_then_concurrent_delete):
            r_del_race = self.client.get(f"/live/v2/meetings/{del_mid}/snapshot", headers=self.owner_headers)
        self.assertEqual(r_del_race.status_code, 200)
        self.assertNotIn("ETag", r_del_race.headers)
        self.assertEqual(
            self.client.get(f"/live/v2/meetings/{del_mid}/snapshot", headers=self.owner_headers).status_code,
            404,
        )

        # 2) workbench_home: concurrent write during wb.home() omits ETag and next poll returns 200 with new state
        h_seed = self.client.get("/live/v2/home", headers=self.owner_headers)
        self.assertEqual(h_seed.status_code, 200)
        etag_home_seed = h_seed.headers["ETag"]

        # Advance write_version once so If-None-Match: etag_home_seed enters wb.home()
        self.wb.rename_meeting(self.owner, race_mid, "并发快照合成会-重命名")

        orig_home = self.wb.home
        concurrent_home_mids = []

        def home_then_concurrent_meeting(*args, **kwargs):
            payload = orig_home(*args, **kwargs)
            created = self.wb.create(self.owner, NewMeeting(title="并发首页新增会", data_scope="synthetic"))
            concurrent_home_mids.append(created["id"])
            return payload

        with patch.object(self.wb, "home", side_effect=home_then_concurrent_meeting):
            h_stale = self.client.get(
                "/live/v2/home",
                headers={**self.owner_headers, "If-None-Match": etag_home_seed},
            )
        self.assertEqual(h_stale.status_code, 200)
        self.assertEqual(len(concurrent_home_mids), 1)
        self.assertNotIn(concurrent_home_mids[0], [m["id"] for m in h_stale.json["meetings"]])
        self.assertNotIn("ETag", h_stale.headers)

        for poll_headers in (
            {**self.owner_headers, "If-None-Match": etag_home_seed},
            self.owner_headers,
        ):
            h_next = self.client.get("/live/v2/home", headers=poll_headers)
            self.assertEqual(h_next.status_code, 200)
            self.assertIn(concurrent_home_mids[0], [m["id"] for m in h_next.json["meetings"]])
            self.assertIn("ETag", h_next.headers)
            self.assertNotEqual(h_next.headers["ETag"], etag_home_seed)

        etag_home_fresh = h_next.headers["ETag"]
        self.assertEqual(
            self.client.get(
                "/live/v2/home",
                headers={**self.owner_headers, "If-None-Match": etag_home_fresh},
            ).status_code,
            304,
        )

    def test_update_readiness_follows_executable_candidate_after_end(self):
        mid = self.wb.create(self.owner, NewMeeting(
            title="已结束会议的待确认问题", data_scope="synthetic",
            permissions=MeetingPermissions(model=True, search=True, auto_search=False),
        ))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="合成讨论记录题目一"))
        work = self.wb.coordinator_work(self.agent)
        segment = work["segments"][-1]
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [dict(
            kind="candidate", title="内部方案怎么定", evidence_need="internal",
            source_refs=[dict(segment_id=segment["id"], revision=segment["revision"])],
        )]}))
        q = self.wb.snapshot(self.owner, mid)["questions"][0]
        self.wb.control(self.owner, mid, "end")
        summary = self.wb.summary_work(self.agent)
        if summary:
            self.wb.finish_summary(self.agent, summary, error="request_failed")

        def assert_installable(expected):
            for url in ("/live/v2/update-readiness", "/live/v2/home"):
                payload = self.client.get(url, headers=self.owner_headers).get_json()
                self.assertEqual(payload.get("update_readiness", payload)["can_install"], expected, url)

        assert_installable(True)
        self.wb.permissions(self.owner, mid, MeetingPermissions(model=True, search=True, auto_search=True))
        self.assertIsNone(self.wb.claim(self.agent))
        assert_installable(True)
        self.wb.action(self.owner, q["id"], QuestionAction(action="prioritize", expected_version=1))
        assert_installable(False)
        self.assertEqual(self.wb.claim(self.agent)["question"]["id"], q["id"])

    def test_repair_never_reuses_a_feishu_draft_revision(self):
        def save(revision, folder):
            return self.client.put("/live/v2/feishu/settings", headers=self.owner_headers,
                                   json={"revision": revision, "enabled": True, "folder": folder})

        first = save(0, "Synth1").json["settings"]
        self.assertEqual(first["revision"], 1)
        stale = [0, first["revision"]]
        for folder in ("Synth2", "Synth3"):
            with self.wb.store.transaction() as db:
                db.execute("UPDATE records SET data='[]' WHERE kind=? AND id=?", (SETTING, self.project_id))
            repair = self.client.get("/live/v2/feishu/settings", headers=self.owner_headers).json["settings"]
            for old in stale:
                self.assertEqual(save(old, "SynthStale").status_code, 409)
            restored = save(repair["revision"], folder)
            self.assertEqual(restored.status_code, 200)
            for old in stale:
                self.assertEqual(save(old, "SynthStale").status_code, 409)
            settings = self.wb.feishu_sync.settings(self.owner)
            self.assertEqual(settings["folder_token"], folder)
            self.assertLess(settings["revision"], 2 ** 53)
            stale.extend([repair["revision"], settings["revision"]])

    def test_settings_and_authorization_are_from_one_read_snapshot(self):
        sync = self.wb.feishu_sync
        other, _ = self._add_second_owner()
        sync.save(self.owner, {"revision": 0, "enabled": True, "folder": "Synth1"})
        recent = sync.recent

        def change_owner_during_read(*args, **kwargs):
            sync.save(other, {"revision": 1, "enabled": True, "folder": "Synth2"})
            return recent(*args, **kwargs)

        with patch.object(sync, "recent", side_effect=change_owner_during_read):
            before = self.client.get("/live/v2/feishu/settings", headers=self.owner_headers).json["settings"]
        after = self.client.get("/live/v2/feishu/settings", headers=self.owner_headers).json["settings"]
        self.assertEqual((before["revision"], before["folder_token"], before["confirmation"]["status"]),
                         (1, "Synth1", "none"))
        self.assertEqual((after["revision"], after["folder_token"], after["confirmation"]["status"]),
                         (2, "Synth2", "self_needs_confirmation"))

    def test_p1_1_and_p2_2_corrupted_feishu_settings_self_heal_and_structured_confirmation(self):
        # P2-2: GET/PUT /live/v2/feishu/settings returns structured confirmation matching home.feishu_needs_confirmation
        r_init = self.client.get("/live/v2/feishu/settings", headers=self.owner_headers)
        self.assertEqual(r_init.status_code, 200)
        self.assertFalse(r_init.json["settings"]["needs_confirmation"])
        self.assertEqual(
            r_init.json["settings"]["confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )
        self.assertNotIn("account_key", r_init.json["settings"])
        self.assertNotIn("authorized_by", r_init.json["settings"])

        r_put_enable = self.client.put(
            "/live/v2/feishu/settings",
            headers=self.owner_headers,
            json={"revision": r_init.json["settings"]["revision"], "enabled": True, "folder": "fldcnSynth", "chat_id": "oc_synthetic_group_01"},
        )
        self.assertEqual(r_put_enable.status_code, 200)
        self.assertFalse(r_put_enable.json["settings"]["needs_confirmation"])
        self.assertEqual(
            r_put_enable.json["settings"]["confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )

        # Second active owner sees self_needs_confirmation in both GET /live/v2/feishu/settings and /live/v2/home
        _, owner2_token = self._add_second_owner()
        owner2_headers = {"Authorization": "Bearer " + owner2_token}
        r_owner2 = self.client.get("/live/v2/feishu/settings", headers=owner2_headers)
        self.assertEqual(r_owner2.status_code, 200)
        self.assertTrue(r_owner2.json["settings"]["needs_confirmation"])
        self.assertEqual(
            r_owner2.json["settings"]["confirmation"],
            {"status": "self_needs_confirmation", "self_needs_confirmation": True, "system_cannot_send": False},
        )

        # P1-1: Corrupted wb_feishu_settings payloads ("[]", "[1]", "123", missing core fields, wrong field types)
        corrupted_rows = [
            "[]",
            "[1]",
            "123",
            "{}",
            json.dumps({"revision": "bad", "enabled": "yes"}),
        ]
        last_revision = r_put_enable.json["settings"]["revision"]
        for raw in corrupted_rows:
            with self.subTest(corrupted_payload=raw):
                with self.wb.store.transaction() as db:
                    db.execute(
                        "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                        (SETTING, self.project_id, raw),
                    )
                r_get = self.client.get("/live/v2/feishu/settings", headers=self.owner_headers)
                self.assertEqual(r_get.status_code, 200)
                self.assertFalse(r_get.json["settings"]["enabled"])
                repair_revision = r_get.json["settings"]["revision"]
                self.assertGreater(repair_revision, last_revision)
                self.assertTrue(r_get.json["settings"]["needs_confirmation"])
                self.assertEqual(
                    r_get.json["settings"]["confirmation"],
                    {"status": "system_cannot_send", "self_needs_confirmation": False, "system_cannot_send": True},
                )
                r_home_bad = self.client.get("/live/v2/home", headers=self.owner_headers)
                self.assertEqual(r_home_bad.status_code, 200)
                self.assertEqual(
                    r_home_bad.json["feishu_needs_confirmation"],
                    {"status": "system_cannot_send", "self_needs_confirmation": False, "system_cannot_send": True},
                )

                # Saving with enabled=False MUST overwrite corrupted row, bump revision, and heal red banner!
                r_heal = self.client.put(
                    "/live/v2/feishu/settings",
                    headers=self.owner_headers,
                    json={"revision": repair_revision, "enabled": False},
                )
                self.assertEqual(r_heal.status_code, 200, r_heal.json)
                last_revision = r_heal.json["settings"]["revision"]
                self.assertGreater(last_revision, repair_revision)
                self.assertFalse(r_heal.json["settings"]["enabled"])
                self.assertFalse(r_heal.json["settings"]["needs_confirmation"])
                self.assertEqual(
                    r_heal.json["settings"]["confirmation"],
                    {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
                )
                r_home_healed = self.client.get("/live/v2/home", headers=self.owner_headers)
                self.assertEqual(
                    r_home_healed.json["feishu_needs_confirmation"],
                    {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
                )
                with self.wb.store.read_transaction() as db:
                    healed_raw = json.loads(
                        db.execute("SELECT data FROM records WHERE kind=? AND id=?", (SETTING, self.project_id)).fetchone()[0]
                    )
                self.assertIsInstance(healed_raw, dict)
                self.assertEqual(healed_raw["revision"], last_revision)
                self.assertFalse(healed_raw["enabled"])

        # Raw malformed JSON row (legacy DB row before json_extract indexes) also returns 200 on GET and self-heals on PUT(enabled=False)
        malformed_db = self.root / "legacy-malformed.sqlite3"
        malformed_app = create_app(
            malformed_db,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings-malformed",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers-malformed.json",
                "WORKBENCH_FEISHU_CLIENT": self.feishu_cli,
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            },
        )
        malformed_wb = malformed_app.extensions["workbench"]
        malformed_seed = malformed_wb.store.seed(title="坏JSON自愈合成项目", fixture=True)
        malformed_headers = {"Authorization": "Bearer " + malformed_seed["members"][0]["token"]}
        malformed_client = malformed_app.test_client()
        with malformed_wb.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_records_meeting_id")
            db.execute("DROP INDEX IF EXISTS idx_records_state")
            db.execute(
                "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                (SETTING, malformed_seed["project_id"], "{malformed-json"),
            )
        r_mal_get = malformed_client.get("/live/v2/feishu/settings", headers=malformed_headers)
        self.assertEqual(r_mal_get.status_code, 200)
        self.assertEqual(
            r_mal_get.json["settings"]["confirmation"],
            {"status": "system_cannot_send", "self_needs_confirmation": False, "system_cannot_send": True},
        )
        r_mal_put = malformed_client.put(
            "/live/v2/feishu/settings",
            headers=malformed_headers,
            json={"revision": r_mal_get.json["settings"]["revision"], "enabled": False},
        )
        self.assertEqual(r_mal_put.status_code, 200)
        self.assertGreater(r_mal_put.json["settings"]["revision"], r_mal_get.json["settings"]["revision"])
        self.assertLess(r_mal_put.json["settings"]["revision"], 2 ** 53)
        self.assertEqual(
            r_mal_put.json["settings"]["confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )
        self.assertEqual(
            malformed_client.get("/live/v2/home", headers=malformed_headers).json["feishu_needs_confirmation"],
            {"status": "none", "self_needs_confirmation": False, "system_cannot_send": False},
        )

    def test_p2_3_prioritize_real_deferred_enters_feishu_awaiting_and_runs_when_research_paused(self):
        from live.provider_settings import SettingsUpdate

        # Configure synthetic provider recipients so data_scope="real" questions can be claimed and finished end-to-end
        provider_settings = self.app.extensions["workbench_settings"]
        upd = SettingsUpdate.model_validate({
            "revision": provider_settings.current.revision,
            "model": {
                "enabled": True,
                "provider": "openai_compatible",
                "base_url": "https://loopback-p23.synthetic.invalid/v1",
                "name": "synthetic-p23-model",
                "api_key": "sk-synthetic-p23-key-000000",
            },
            "search": {
                "enabled": True,
                "provider": "tavily",
                "base_url": "https://search-p23.synthetic.invalid",
                "use_model_key": False,
                "api_key": "sk-synthetic-p23-key-000000",
            },
        })
        r_prov = self.client.put("/live/v2/settings", headers=self.owner_headers, json=upd.model_dump())
        self.assertEqual(r_prov.status_code, 200, r_prov.json)

        sync: FeishuSync = self.wb.feishu_sync
        sync.save(self.owner, {"revision": 0, "enabled": True, "folder": "fldcnRealP23", "chat_id": "oc_synthetic_group_01"})
        before_created = len(self.feishu_cli.created)

        real_mid = self.wb.create(self.owner, NewMeeting(title="真实范围提优与暂停合成会", data_scope="real"))["id"]
        self.wb.utterance(self.owner, real_mid, Utterance(segment_id="p23-seg-1", text="请核对 HTTP 9110 缓存校验条款。"))
        with self.wb.store.read_transaction() as db:
            rseg = self.wb._final_utterances(db, self.wb.store._get(db, "wb_meeting", real_mid))[0]
        rref = [{"segment_id": rseg["id"], "revision": rseg["revision"]}]

        # Pause automatic research on this meeting!
        self.wb.control(self.owner, real_mid, "pause_research")
        self.assertTrue(self.wb.snapshot(self.owner, real_mid)["meeting"]["research_paused"])

        # Insert an unprioritized automatic question (remains held) and a deferred inferred question (to be prioritized)
        q_held = self._put_question(
            real_mid, origin="coordinator", request_kind="explicit", initial_request_kind="explicit",
            defer_research=False, state="queued", public_query="RFC 9110 held", source_refs=rref,
            title="核对公开缓存规则",
        )
        q_prio = self._put_question(
            real_mid, origin="coordinator", request_kind="inferred", initial_request_kind="inferred",
            defer_research=True, state="queued", public_query="RFC 9110 caching", source_refs=rref,
            # A random hex ID in a visible title can look like a phone number.
            title="核对公开缓存校验语义",
        )
        with self.wb.store.transaction() as db:
            for qid in (q_held["id"], q_prio["id"]):
                stored = self.wb.store._get(db, "wb_question", qid)
                stored["answer_context"] = "no_memory"
                stored["public_query_origin"] = "model"
                self.wb.store._put(db, "wb_question", qid, stored)

        # While paused and unprioritized, neither question is claimed
        self.assertIsNone(self.wb.claim(self.agent))
        self.assertEqual(self.wb.snapshot(self.owner, real_mid)["automation_progress"]["held_questions"], 2)

        # Prioritize q_prio while research_paused=True -> clears defer_research, marks feishu_review_required=True, and unblocks claim!
        prioritized = self.wb.action(self.owner, q_prio["id"], QuestionAction(action="prioritize", expected_version=1))
        self.assertEqual(prioritized["priority"], 1)
        self.assertFalse(prioritized["defer_research"])
        self.assertTrue(prioritized["feishu_review_required"])
        self.assertFalse(_automatic(prioritized))
        self.assertEqual(self.wb.snapshot(self.owner, real_mid)["automation_progress"]["held_questions"], 1)
        self.assertFalse(self.wb.update_readiness(self.owner)["can_install"])
        self.assertEqual(self.wb.update_readiness(self.owner), self.wb.home(self.owner)["update_readiness"])

        claimed = self.wb.claim(self.agent)
        self.assertIsNotNone(claimed, "暂停态点优先处理的题目必须可被 claim 执行")
        self.assertEqual(claimed["question"]["id"], q_prio["id"])
        # Unprioritized automatic question remains held while research_paused=True
        self.assertIsNone(self.wb.claim(self.agent))

        public_res = validate_result({
            "answer": "RFC 9110 规定了 ETag 缓存校验语义。",
            "evidence_status": "supported",
            "sources": [{
                "id": "src-rfc",
                "title": "RFC 9110",
                "url": "https://www.rfc-editor.org/rfc/rfc9110",
                "text": "ETag header field provides current entity-tag.",
                "read_status": "read",
                "content_hash": digest("ETag header field provides current entity-tag."),
            }],
            "claims": [{"text": "ETag 提供实体标签校验。", "source_id": "src-rfc", "quote": "ETag header field provides current entity-tag."}],
            "uncertainty": [],
            "brief": {
                "short_answer": "RFC 9110 定义了 ETag 实体校验。",
                "key_points": [{"text": "提供实体标签校验。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "依据公开标准原文。",
            },
        })
        finished_q = self.wb.finish(self.agent, claimed, public_res)
        self.assertEqual(finished_q["state"], "completed")

        # 0 automatic Feishu sends, AND enters awaiting manual review projection!
        self.assertFalse(sync.process_one())
        self.assertEqual(len(self.feishu_cli.created), before_created)
        snap_after = self.wb.snapshot(self.owner, real_mid, include_document_content=False)
        self.assertEqual(snap_after["feishu_pending_status"], "ok")
        self.assertIn(q_prio["id"], snap_after["feishu_pending_by_question"])
        self.assertEqual(snap_after["feishu_pending_by_question"][q_prio["id"]][0]["state"], "awaiting")


if __name__ == "__main__":
    unittest.main()
