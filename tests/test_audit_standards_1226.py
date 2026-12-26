"""Adversarial regression matrix for WP-1 core data deletion, settings tolerance, and source dedup."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from live.meeting_ask import MeetingAsk
from tests.loopback_http import LoopbackThreadingHTTPServer
from live.provider_settings import ProviderSettings, credential_endpoint
from live.source_reader import (
    Researcher,
    _canonical_query_suffix,
    _canonical_source_key,
    _prefetch_candidate_key,
)
from live.store import LiveError
from live.workbench_contracts import (
    AudioImportFinish,
    NewMeeting,
    TranscriptCorrection,
    Utterance,
)
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app
from tests import test_memory_learning_quality_runtime as quality
from tests.test_workbench_ask_session import CaptureModel


class AskPurgeIntegrity1226Test(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        provider = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        self.provider = provider
        provider.calls, provider.on_call = [], None
        threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(provider.server_close)
        self.addCleanup(provider.shutdown)
        env_patch = patch.dict(os.environ, {
            "ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{provider.server_port}",
            "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
            "ZSJH_LIVE_MODEL_NAME": "ask-fixture",
            "ZSJH_LIVE_MODEL_API_KEY": "",
            "ZSJH_WB_MODEL_APPROVED": "true",
            "ZSJH_WB_SEARCH_APPROVED": "false",
            "ZSJH_WB_SEARCH_PROVIDER": "tavily",
            "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
            "ZSJH_LIVE_MODEL_USAGE_DB": str(self.root / "model-usage.sqlite3"),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.config = {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
        }
        self.app = create_app(self.root / "state.sqlite3", self.config)
        self.store = self.app.extensions["live_store"]
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.agent = self.store.authenticate("fixture-agent-3")
        self.wb = self.app.extensions["workbench"]
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.headers = {"Authorization": "Bearer fixture-owner-0"}

    def api(self, method, path, data=None, *, status=200):
        resp = self.app.test_client().open(
            "/live/v2/" + path,
            method=method,
            headers=self.headers,
            json=data,
        )
        self.assertEqual(resp.status_code, status, resp.get_json())
        return resp.get_json()

    def make_ended_meeting(self, title, quote, *, days=2, seg_id="seg-main"):
        mid = self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id=seg_id, text=quote))
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            m.update(created_at=time.time() - days * 86400, state="ended")
            self.wb._save(db, m)
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", f"settings/memory/history/{mid}", {"allowed": True, "recipient_id": recipient})
        return mid

    def _first_segment(self, mid: str) -> dict:
        with self.store.read_transaction() as db:
            segs = self.store._all_by_meeting(db, "wb_segment", mid)
        self.assertTrue(segs)
        return segs[0]

    def _correct_first_segment(self, mid: str, new_text: str):
        seg = self._first_segment(mid)
        return self.wb.correct_transcript(
            self.owner,
            mid,
            seg["id"],
            TranscriptCorrection(expected_revision=seg["revision"], text=new_text),
        )

    def _all_records_blob(self) -> str:
        with self.store.read_transaction() as db:
            rows = db.execute("SELECT kind, id, data FROM records").fetchall()
        return "\n".join(f"{k}|{i}|{d}" for k, i, d in rows)

    def test_1_global_ask_edit_pending_check_and_delete_meeting_scrubs_question_and_title(self):
        sentinel_q = "星曜算力一期阈值最终定在多少？哨兵甲771"
        mid = self.make_ended_meeting("星曜算力春季评审", "星曜算力一期阈值最终定在千分之三。")
        sid = self.api("POST", "ask/session", {}, status=201)["session_id"]

        # Displayed turn
        ans = self.api("POST", "ask", {"session_id": sid, "question": sentinel_q})
        self.assertEqual(ans["status"], "answered")
        shown = self.api("POST", "ask", {"session_id": sid, "turn_id": ans["turn_id"], "display": True})
        self.assertIn("千分之三", shown["answer"])

        # Start a second undisplayed answered turn in memory to verify _pending_answer evidence liveness check
        undisplayed_q = "星曜算力一期阈值复核谁负责？哨兵乙772"
        undisplayed = self.api("POST", "ask", {"session_id": sid, "question": undisplayed_q})
        self.assertEqual(undisplayed["status"], "answered")
        self.assertEqual(self.api("GET", f"ask/session/{sid}").get("pending_answer", {}).get("status"), "ready")

        # Edit segment via correct_transcript (no lock-inversion timeout, pending_answer invalidated immediately)
        self._correct_first_segment(mid, "星曜算力一期阈值最终改为千分之二。")
        session_after_edit = self.api("GET", f"ask/session/{sid}")
        self.assertNotIn("pending_answer", session_after_edit)
        self.assertEqual(session_after_edit["turns"][0]["status"], "forgotten")
        listed_after_edit = self.api("GET", "ask/sessions")["sessions"]
        self.assertTrue(any(s["session_id"] == sid for s in listed_after_edit))
        # Undisplayed stale turn must also reject display with 409
        self.api("POST", "ask", {"session_id": sid, "turn_id": undisplayed["turn_id"], "display": True}, status=409)

        # Delete meeting -> scrubs question text, source_meeting_ids, and session title
        self.wb.delete_meeting(self.owner, mid, mid)
        session_after_del = self.api("GET", f"ask/session/{sid}")
        self.assertEqual(session_after_del["turns"][0]["status"], "forgotten")
        self.assertEqual(session_after_del["turns"][0]["question"], "")
        listed_after_del = self.api("GET", "ask/sessions")["sessions"]
        target_session = next(s for s in listed_after_del if s["session_id"] == sid)
        self.assertEqual(target_session["title"], "问 Vera")

        blob = self._all_records_blob()
        self.assertNotIn(sentinel_q, blob)
        self.assertNotIn("哨兵甲771", blob)
        self.assertNotIn(mid, blob)

    def test_2_retranscription_and_fresh_meeting_ask_restart_scrub_on_delete(self):
        sentinel_q = "海风音频导入重转写口径是什么？哨兵丙881"
        mid = self.wb.create(
            self.owner,
            NewMeeting(title="海风导入评审", input_kind="audio_file", data_scope="synthetic"),
        )["id"]
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(segment_id="imp-s1", text="海风音频导入重转写口径最终采用双轨校验。"),
        )
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            rel_audio = f"{m['directory']}/01-原始音频-imp1.wav"
            audio_file = self.wb.writer_for(m).path(rel_audio)
            audio_file.parent.mkdir(parents=True, exist_ok=True)
            audio_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            m["audio_import"] = {
                "import_id": "imp1",
                "state": "completed",
                "original_state": "saved",
                "original_path": rel_audio,
                "audio_digest": "a" * 64,
                "duration_ms": 4000,
            }
            m["state"] = "ended"
            m["ended_at"] = time.time()
            self.wb._save(db, m)
            seg = self.store._all_by_meeting(db, "wb_segment", mid)[0]
            seg.update(capture_epoch="imp1", audio_start_ms=0, audio_end_ms=2000)
            self.store._put(db, "wb_segment", f"{mid}:{seg['id']}", seg)

        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", f"settings/memory/history/{mid}", {"allowed": True, "recipient_id": recipient})

        sid = self.api("POST", "ask/session", {}, status=201)["session_id"]
        ans = self.api("POST", "ask", {"session_id": sid, "question": sentinel_q})
        self.api("POST", "ask", {"session_id": sid, "turn_id": ans["turn_id"], "display": True})

        # Simulate completed retranscription replacing segment imp-s1 -> triggers purge_segment
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            m["audio_retranscription"] = {
                "retranscription_id": "rt1",
                "state": "processing",
                "base_epoch": m.get("transcript_revision_epoch", 0),
                "audio_digest": "a" * 64,
                "duration_ms": 4000,
                "processed_ms": 0,
            }
            self.store._put(db, "wb_retranscript", f"{mid}:rt-s1", {
                "id": "rt-s1",
                "segment_id": "rt-s1",
                "meeting_id": mid,
                "type": "transcript.final",
                "source": "file",
                "capture_epoch": "rt1",
                "event_seq": 1,
                "revision": 1,
                "audio_start_ms": 0,
                "audio_end_ms": 2000,
                "text": "海风音频导入重转写口径最终改为三轨校验。",
                "occurred_at": "2026-12-26T01:00:00Z",
            })
            self.wb._finish_retranscription(db, m, self.agent, AudioImportFinish(import_id="rt1", state="completed"))

        # Recreate MeetingAsk instance (simulating process restart dropping in-memory sessions)
        self.wb.meeting_ask = MeetingAsk(self.wb, self.wb.provider_settings)
        self.wb.delete_meeting(self.owner, mid, mid)

        blob = self._all_records_blob()
        self.assertNotIn(sentinel_q, blob)
        self.assertNotIn("哨兵丙881", blob)
        self.assertNotIn(mid, blob)
        with self.store.read_transaction() as db:
            saved_session = self.store._get(db, "wb_ask_session", sid)
            self.assertEqual(saved_session["title"], "问 Vera")

    def test_3_4_5_legacy_turn_mixed_sessions_and_multi_meeting_turn_deletion(self):
        mid_a = self.make_ended_meeting("银杏春季架构会", "银杏网关限流最终定在每秒五百次。", days=10, seg_id="seg-a")
        mid_b = self.make_ended_meeting("银杏秋季架构会", "银杏网关限流最终提升到每秒八百次。", days=1, seg_id="seg-b")

        # Case 3: Pre-upgrade legacy wb_ask_turn without source_meeting_ids -> edit -> delete
        sid_legacy = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_legacy = "《银杏春季架构会》里银杏网关限流是多少？旧版哨兵901"
        ans_leg = self.api("POST", "ask", {"session_id": sid_legacy, "question": q_legacy})
        self.api("POST", "ask", {"session_id": sid_legacy, "turn_id": ans_leg["turn_id"], "display": True})
        with self.store.transaction() as db:
            turn_key = f"{sid_legacy}:{ans_leg['turn_id']}"
            rec = self.store._get(db, "wb_ask_turn", turn_key)
            rec.pop("source_meeting_ids", None)
            self.store._put(db, "wb_ask_turn", turn_key, rec)

        # Case 4: Shared session containing Turn 1 (Meeting A) and Turn 2 (Meeting B)
        sid_mixed = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_a = "《银杏春季架构会》银杏网关限流怎么定的？混合甲902"
        q_b = "《银杏秋季架构会》银杏网关限流怎么定的？混合乙903"
        t_a = self.api("POST", "ask", {"session_id": sid_mixed, "question": q_a})
        self.api("POST", "ask", {"session_id": sid_mixed, "turn_id": t_a["turn_id"], "display": True})
        t_b = self.api("POST", "ask", {"session_id": sid_mixed, "question": q_b})
        self.api("POST", "ask", {"session_id": sid_mixed, "turn_id": t_b["turn_id"], "display": True})

        # Case 5: Single comparison turn citing BOTH Meeting A and Meeting B -> edit A -> delete B
        mid_c = self.make_ended_meeting("青松一期评审会", "青松缓存过期最终定为十分钟。", days=8, seg_id="seg-c")
        mid_d = self.make_ended_meeting("青松二期评审会", "青松缓存过期最终缩短为五分钟。", days=2, seg_id="seg-d")
        self.provider.on_call = lambda prompt: {
            "status": "answered",
            "short_answer": "两场评审分别定为十分钟与五分钟。",
            "evidence_ids": [u["id"] for u in prompt["utterances"][:2]],
        }
        sid_multi = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_multi = "对比各场会议中青松缓存过期分别是怎么定的？跨会哨兵904"
        t_multi = self.api("POST", "ask", {"session_id": sid_multi, "question": q_multi})
        shown_multi = self.api("POST", "ask", {"session_id": sid_multi, "turn_id": t_multi["turn_id"], "display": True})
        self.assertEqual({c["meeting_id"] for c in shown_multi["citations"]}, {mid_c, mid_d})
        self.provider.on_call = None

        # Edit Meeting A (legacy + mixed) and Meeting C (multi), then delete Meeting A and Meeting D
        self._correct_first_segment(mid_a, "银杏网关限流最终定在每秒六百次。")
        self.wb.delete_meeting(self.owner, mid_a, mid_a)

        self._correct_first_segment(mid_c, "青松缓存过期最终定为十二分钟。")
        self.wb.delete_meeting(self.owner, mid_d, mid_d)

        # Verify Case 3 (legacy turn wiped)
        leg_view = self.api("GET", f"ask/session/{sid_legacy}")
        self.assertEqual(leg_view["turns"][0]["question"], "")
        self.assertEqual(leg_view["turns"][0]["status"], "forgotten")

        # Verify Case 4 (A turn wiped, session title promoted to B's question, B turn intact)
        mixed_view = self.api("GET", f"ask/session/{sid_mixed}")
        self.assertEqual(mixed_view["turns"][0]["question"], "")
        self.assertEqual(mixed_view["turns"][0]["status"], "forgotten")
        self.assertEqual(mixed_view["turns"][1]["question"], q_b)
        self.assertEqual(mixed_view["turns"][1]["status"], "answered")
        sessions_by_id = {s["session_id"]: s["title"] for s in self.api("GET", "ask/sessions")["sessions"]}
        self.assertEqual(sessions_by_id[sid_legacy], "问 Vera")
        self.assertEqual(sessions_by_id[sid_mixed], q_b[:60])

        # Verify Case 5 (multi-meeting turn edited on C then deleted via D -> wiped)
        multi_view = self.api("GET", f"ask/session/{sid_multi}")
        self.assertEqual(multi_view["turns"][0]["question"], "")
        self.assertEqual(multi_view["turns"][0]["status"], "forgotten")
        self.assertEqual(sessions_by_id[sid_multi], "问 Vera")

        blob = self._all_records_blob()
        for erased in ("旧版哨兵901", "混合甲902", "跨会哨兵904", mid_a, mid_d):
            self.assertNotIn(erased, blob)
        self.assertIn("混合乙903", blob)

    def test_6_early_local_exits_and_excluded_history_turns_scrubbed_on_delete(self):
        # Sub-case A: _prepare_global -> not citations (empty transcript meeting) -> _local early exit
        mid_no_match = self.wb.create(self.owner, NewMeeting(title="白桦冷启动会", data_scope="synthetic"))["id"]
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid_no_match)
            m.update(created_at=time.time() - 86400, state="ended")
            self.wb._save(db, m)
        sid_nm = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_nm = "紫薇跨域容灾切换窗口期是几点？无匹配哨兵911"
        res_nm = self.api("POST", "ask", {"session_id": sid_nm, "question": q_nm, "scope_meeting_id": mid_no_match})
        self.assertEqual(res_nm["status"], "local")
        self.wb.delete_meeting(self.owner, mid_no_match, mid_no_match)

        # Sub-case B: _prepare_global -> excluded from history -> early _save_turn local exit
        mid_excl = self.make_ended_meeting("红枫归档评审", "红枫备份周期最终定为每日凌晨。", seg_id="seg-ex")
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", f"settings/memory/history/{mid_excl}", {"allowed": False, "excluded": True, "recipient_id": recipient})
        sid_ex = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_ex = "《红枫归档评审》里红枫备份周期怎么定的？排除哨兵912"
        res_ex = self.api("POST", "ask", {"session_id": sid_ex, "question": q_ex})
        self.assertEqual(res_ex["status"], "local")
        self.assertIn("排除", res_ex["answer"])
        self.wb.delete_meeting(self.owner, mid_excl, mid_excl)

        sessions_by_id = {s["session_id"]: s["title"] for s in self.api("GET", "ask/sessions")["sessions"]}
        self.assertEqual(sessions_by_id[sid_nm], "问 Vera")
        self.assertEqual(sessions_by_id[sid_ex], "问 Vera")
        blob = self._all_records_blob()
        for erased in ("无匹配哨兵911", "排除哨兵912", mid_no_match, mid_excl):
            self.assertNotIn(erased, blob)

    def test_7_use_available_partial_excluded_and_followup_topic_scrubbed_on_delete(self):
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]

        # Sub-case 7A: single unapproved meeting -> approve -> use_available=True -> local turn -> delete_meeting
        mid_unapproved = self.make_ended_meeting("霜降网关评审", "霜降网关限流最终定为两百。", seg_id="seg-ua")
        self.api("PUT", f"settings/memory/history/{mid_unapproved}", {"allowed": False, "recipient_id": recipient})
        sid_ua = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_ua = "《霜降网关评审》霜降网关限流是多少？未授全剥哨兵931"
        approve_ua = self.api("POST", "ask", {"session_id": sid_ua, "question": q_ua})
        self.assertEqual(approve_ua["status"], "approve")
        local_ua = self.api("POST", "ask", {
            "session_id": sid_ua, "turn_id": approve_ua["turn_id"], "use_available": True,
        })
        self.assertEqual(local_ua["status"], "local")
        self.wb.delete_meeting(self.owner, mid_unapproved, mid_unapproved)

        # Sub-case 7B: multi-meeting (A approved + B unapproved) -> approve -> use_available=True -> display -> delete B
        mid_ok = self.make_ended_meeting("谷雨一期评审", "谷雨网关超时最终定为三秒。", days=5, seg_id="seg-ok")
        mid_pend = self.make_ended_meeting("谷雨二期评审", "谷雨网关超时最终定为五秒。", days=1, seg_id="seg-pend")
        self.api("PUT", f"settings/memory/history/{mid_pend}", {"allowed": False, "recipient_id": recipient})
        sid_part = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_part = "对比各场会议中谷雨网关超时是怎么定的？半剥哨兵932"
        approve_part = self.api("POST", "ask", {"session_id": sid_part, "question": q_part})
        self.assertEqual(approve_part["status"], "approve")
        self.assertTrue(approve_part.get("can_use_available"))
        ans_part = self.api("POST", "ask", {
            "session_id": sid_part, "turn_id": approve_part["turn_id"], "use_available": True,
        })
        self.assertEqual(ans_part["status"], "answered")
        self.api("POST", "ask", {"session_id": sid_part, "turn_id": ans_part["turn_id"], "display": True})
        self.wb.delete_meeting(self.owner, mid_pend, mid_pend)

        # Sub-case 7C: multi-meeting (C approved + D excluded) -> answered from C -> display -> delete D
        mid_c = self.make_ended_meeting("立冬一期评审", "立冬缓存分片最终定为四组。", days=5, seg_id="seg-mc")
        mid_d = self.make_ended_meeting("立冬二期评审", "立冬缓存分片最终定为八组。", days=1, seg_id="seg-md")
        self.api("PUT", f"settings/memory/history/{mid_d}", {"allowed": False, "excluded": True, "recipient_id": recipient})
        sid_excl_mix = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_excl_mix = "对比各场会议中立冬缓存分片是怎么定的？半排哨兵933"
        ans_mix = self.api("POST", "ask", {"session_id": sid_excl_mix, "question": q_excl_mix})
        self.assertEqual(ans_mix["status"], "answered")
        self.api("POST", "ask", {"session_id": sid_excl_mix, "turn_id": ans_mix["turn_id"], "display": True})
        self.wb.delete_meeting(self.owner, mid_d, mid_d)

        # Sub-case 7D: disputed local turn -> exclude meeting -> followup inherits topic -> early local exit -> delete meeting
        mid_disp = self.make_ended_meeting("小雪分歧评审", "小雪压测并发最终定为一千。", days=2, seg_id="seg-dp")
        with self.store.transaction() as db:
            seg = self.store._all_by_meeting(db, "wb_segment", mid_disp)[0]
            seg["transcript_disputed"] = True
            seg["relisten_alternative"] = "小雪压测并发最终定为两千。"
            self.store._put(db, "wb_segment", f"{mid_disp}:{seg['id']}", seg)
        sid_fu = self.api("POST", "ask/session", {}, status=201)["session_id"]
        q_fu_1 = "《小雪分歧评审》小雪压测并发怎么定的？分歧追问哨兵934"
        res_fu_1 = self.api("POST", "ask", {"session_id": sid_fu, "question": q_fu_1})
        self.assertEqual(res_fu_1["status"], "local")
        self.api("PUT", f"settings/memory/history/{mid_disp}", {"allowed": False, "excluded": True, "recipient_id": recipient})
        res_fu_2 = self.api("POST", "ask", {"session_id": sid_fu, "question": "那谁来负责的？"})
        self.assertEqual(res_fu_2["status"], "local")
        self.wb.delete_meeting(self.owner, mid_disp, mid_disp)

        sessions_by_id = {s["session_id"]: s["title"] for s in self.api("GET", "ask/sessions")["sessions"]}
        for sid in (sid_ua, sid_part, sid_excl_mix, sid_fu):
            self.assertEqual(sessions_by_id[sid], "问 Vera")
        blob = self._all_records_blob()
        for erased in (
            "未授全剥哨兵931",
            "半剥哨兵932",
            "半排哨兵933",
            "分歧追问哨兵934",
            mid_unapproved,
            mid_pend,
            mid_d,
            mid_disp,
        ):
            self.assertNotIn(erased, blob)
        self.assertIn(mid_ok, blob)
        self.assertIn(mid_c, blob)


class ArtifactAskPurge1226Test(unittest.TestCase):
    setUp = quality.MemoryQualityRuntimeTest.setUp
    fixture_reply = quality.MemoryQualityRuntimeTest.fixture_reply
    default_reply = staticmethod(quality.MemoryQualityRuntimeTest.default_reply)
    meeting = quality.MemoryQualityRuntimeTest.meeting
    drain = quality.MemoryQualityRuntimeTest.drain
    tick = quality.MemoryQualityRuntimeTest.tick

    def api(self, method, path, data=None, status=200):
        result = self.app.test_client().open(
            "/live/v2/" + path,
            method=method,
            headers={"Authorization": "Bearer fixture-owner-0"},
            json=data,
        )
        self.assertEqual(result.status_code, status, result.get_json())
        return result.get_json()

    def test_6c_artifact_backed_ask_turn_scrubs_question_and_title_when_supporting_meetings_deleted(self):
        rule_text = "云杉网关交付须附压测核验单。"
        unrelated_rule = "灯塔餐叙报销须附用餐签到表。"
        question_text = "云杉网关交付需要附什么？成品哨兵921"
        unrelated_q = "灯塔餐叙报销需要附什么？保留哨兵922"
        second_q = "云杉网关交付核验单要求是什么？成品哨兵923"

        def learn_reply(prompt):
            if "cards" in prompt:
                return {"card_ids": [1]}
            for text, key, subject in (
                (rule_text, "交付", "云杉网关"),
                (unrelated_rule, "报销", "灯塔餐叙"),
            ):
                if ref := quality.evidence_id(prompt, text):
                    return {"entries": [quality.draft(text, [ref], key=key, subject=subject)]}
            return {"entries": []}

        self.model_reply = learn_reply
        mid_1 = self.meeting([rule_text])
        mid_2 = self.meeting([rule_text])
        mid_unrelated = self.meeting([unrelated_rule])
        self.drain()

        self.api("PUT", "settings/business-memory", {
            "recipient_id": self.recipient,
            "enabled": True,
            "artifact_contract": 1,
        })
        sid = self.api("POST", "ask/session", {}, status=201)["session_id"]
        created = self.api("POST", "ask", {"session_id": sid, "question": question_text})
        shown = self.api("POST", "ask", {"session_id": sid, "turn_id": created["turn_id"], "display": True})
        self.assertEqual(shown["status"], "answered")
        self.assertIn(rule_text, shown["answer"])

        # Unrelated artifact session (plus an undisplayed pending turn) must survive deleting mid_1/mid_2
        sid_keep = self.api("POST", "ask/session", {}, status=201)["session_id"]
        keep_created = self.api("POST", "ask", {"session_id": sid_keep, "question": unrelated_q})
        self.api("POST", "ask", {"session_id": sid_keep, "turn_id": keep_created["turn_id"], "display": True})
        keep_pending = self.api("POST", "ask", {"session_id": sid_keep, "question": unrelated_q})

        # Deleting mid_1 bumps the duplicate-backed card version, invalidating and scrubbing the pre-deletion turn
        self.wb.delete_meeting(self.owner, mid_1, mid_1)
        after_first = self.api("GET", f"ask/session/{sid}")["turns"][0]
        self.assertEqual(after_first["status"], "forgotten")
        self.assertEqual(after_first["question"], "")

        # Unrelated session and its undisplayed pending turn remain valid
        keep_view = self.api("GET", f"ask/session/{sid_keep}")
        self.assertEqual(keep_view["turns"][0]["status"], "answered")
        self.assertEqual(keep_view["turns"][0]["question"], unrelated_q)
        self.assertEqual(keep_view.get("pending_answer", {}).get("turn_id"), keep_pending["turn_id"])

        # Ask again against the surviving single-source card (mid_2), then delete mid_2 -> scrubbed
        sid_2 = self.api("POST", "ask/session", {}, status=201)["session_id"]
        created_2 = self.api("POST", "ask", {"session_id": sid_2, "question": second_q})
        shown_2 = self.api("POST", "ask", {"session_id": sid_2, "turn_id": created_2["turn_id"], "display": True})
        self.assertEqual(shown_2["status"], "answered")
        self.wb.delete_meeting(self.owner, mid_2, mid_2)

        after_last = self.api("GET", f"ask/session/{sid_2}")["turns"][0]
        self.assertEqual(after_last["status"], "forgotten")
        self.assertEqual(after_last["question"], "")
        sessions_by_id = {s["session_id"]: s["title"] for s in self.api("GET", "ask/sessions")["sessions"]}
        self.assertEqual(sessions_by_id[sid], "问 Vera")
        self.assertEqual(sessions_by_id[sid_2], "问 Vera")
        self.assertEqual(sessions_by_id[sid_keep], unrelated_q[:60])

        with self.store.read_transaction() as db:
            blob = "\n".join(r[0] for r in db.execute("SELECT data FROM records").fetchall())
        for erased in ("成品哨兵921", question_text, "成品哨兵923", second_q, mid_1, mid_2):
            self.assertNotIn(erased, blob)
        self.assertIn("保留哨兵922", blob)
        self.assertIn(mid_unrelated, blob)


class ProviderSettingsTolerance1226Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.settings_file = self.root / "providers.json"

    def _write_json(self, payload: dict):
        self.settings_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.settings_file.chmod(0o600)

    def test_1_invalid_legacy_backup_profiles_are_dropped_preserving_active_revision_caf_and_speech(self):
        payload = {
            "revision": 2,
            "keep_original_caf": True,
            "model": {
                "provider": "openai_compatible",
                "base_url": "https://gw.example.com/v1",
                "name": "qwen-max",
                "api_key": "sk-synthetic-active-key-111111",
                "enabled": True,
                "json_mode": True,
            },
            "search": {
                "provider": "tavily",
                "base_url": "https://api.tavily.com",
                "api_key": "tvly-synthetic-key-222222",
                "enabled": True,
                "use_model_key": False,
            },
            "search_key_scope": credential_endpoint("tavily", "https://api.tavily.com"),
            "speech": {
                "live_provider": "apple_local",
                "file_provider": "apple_local",
                "custom_hotwords": ["合成术语甲", "合成术语乙"],
            },
            "model_profiles": [
                {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "name": "deepseek-chat",
                    "api_key": "sk-synthetic-deepseek-backup-333333",
                    "enabled": True,
                },
                {
                    "provider": "openai_compatible",
                    "base_url": "https://gw.example.com/模型",
                    "name": "legacy-non-ascii",
                    "api_key": "sk-synthetic-legacy-bad-1",
                },
                {
                    "provider": "openai_compatible",
                    "base_url": "https://gw.example.com/%e4%b8%ad",
                    "name": "legacy-lower-hex",
                    "api_key": "sk-synthetic-legacy-bad-2",
                },
            ],
        }
        self._write_json(payload)
        ps = ProviderSettings(self.settings_file)

        self.assertEqual(ps.current.revision, 2)
        self.assertTrue(ps.current.keep_original_caf)
        self.assertEqual(list(ps.current.speech.custom_hotwords), ["合成术语甲", "合成术语乙"])
        self.assertTrue(ps.current.model.enabled)
        self.assertEqual(ps.current.model.api_key, "sk-synthetic-active-key-111111")
        self.assertTrue(ps.current.search.enabled)
        self.assertEqual(ps.current.search.api_key, "tvly-synthetic-key-222222")

        by_name = {p.name: p for p in ps.model_profiles}
        self.assertEqual(set(by_name), {"qwen-max", "deepseek-chat"})
        self.assertEqual(by_name["deepseek-chat"].api_key, "sk-synthetic-deepseek-backup-333333")
        self.assertIn("忽略失效备用项", ps.load_error)

    def test_2_invalid_active_model_preserves_independent_tavily_and_official_deepseek_backup_keys(self):
        payload = {
            "revision": 5,
            "keep_original_caf": True,
            "model": {
                "provider": "openai_compatible",
                "base_url": "https://gw.example.com/模型",
                "name": "bad-active-gateway",
                "api_key": "sk-synthetic-bad-active-444444",
                "enabled": True,
            },
            "search": {
                "provider": "tavily",
                "base_url": "https://api.tavily.com",
                "api_key": "tvly-synthetic-independent-555555",
                "enabled": True,
                # Omit use_model_key to verify provider-default (False for tavily) resolution
            },
            "search_key_scope": credential_endpoint("tavily", "https://api.tavily.com"),
            "model_profiles": [
                {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "name": "deepseek-flash",
                    "api_key": "sk-synthetic-official-flash-666666",
                    "enabled": True,
                },
                {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com/v1",
                    "name": "deepseek-reasoner",
                    "api_key": "sk-synthetic-official-reasoner-777777",
                    "enabled": True,
                },
            ],
        }
        self._write_json(payload)
        ps = ProviderSettings(self.settings_file)

        self.assertEqual(ps.current.revision, 5)
        self.assertTrue(ps.current.keep_original_caf)
        self.assertFalse(ps.current.model.enabled)
        self.assertEqual(ps.current.model.api_key, "")

        # Independent Tavily search remains enabled with its key intact
        self.assertTrue(ps.current.search.enabled)
        self.assertEqual(ps.current.search.provider, "tavily")
        self.assertEqual(ps.current.search.api_key, "tvly-synthetic-independent-555555")

        # Official DeepSeek backup profiles must NOT have their keys wiped by placeholder deepseek-flash
        backups = {p.name: p.api_key for p in ps.model_profiles}
        self.assertEqual(backups.get("deepseek-flash"), "sk-synthetic-official-flash-666666")
        self.assertEqual(backups.get("deepseek-reasoner"), "sk-synthetic-official-reasoner-777777")
        self.assertIn("当前模型接口地址不符合安全规范", ps.load_error)

        # Saving an unrelated settings page (archive/speech via model_copy) must keep backup keys and reset warning
        archive_candidate = ps.current.model_copy(update={
            "revision": ps.current.revision + 1,
            "keep_original_caf": False,
        })
        ps.commit(archive_candidate)
        self.assertIn("当前模型接口地址不符合安全规范", ps.load_error)
        reloaded = ProviderSettings(self.settings_file)
        self.assertFalse(reloaded.current.keep_original_caf)
        self.assertTrue(reloaded.current.search.enabled)
        self.assertEqual(reloaded.current.search.api_key, "tvly-synthetic-independent-555555")
        reloaded_backups = {p.name: p.api_key for p in reloaded.model_profiles}
        self.assertEqual(reloaded_backups.get("deepseek-flash"), "sk-synthetic-official-flash-666666")
        self.assertEqual(reloaded_backups.get("deepseek-reasoner"), "sk-synthetic-official-reasoner-777777")

    def test_3_root_level_unknown_key_or_corrupted_non_model_fields_fail_closed(self):
        for bad_payload in (
            {"revision": 3, "keep_original_caf": "not-a-boolean", "model": {}, "search": {}},
            {"revision": 3, "keep_original_caf": True, "unexpected_root_field": 1, "model": {}, "search": {}},
            ["not-a-json-object"],
        ):
            with self.subTest(payload=bad_payload), patch.dict(os.environ, {}, clear=True):
                self.settings_file.write_text(json.dumps(bad_payload), encoding="utf-8")
                self.settings_file.chmod(0o600)
                ps = ProviderSettings(self.settings_file)
                self.assertEqual(ps.current.revision, 0)
                self.assertFalse(ps.current.keep_original_caf)
                self.assertFalse(ps.current.model.enabled)
                self.assertFalse(ps.current.search.enabled)
                self.assertIn("无法读取", ps.load_error)


class SourceReaderDedupAndQuery1226Test(unittest.TestCase):
    def test_1_readable_body_wins_over_higher_title_score_metadata_only_in_equivalent_url_group(self):
        body_text = (
            "GB/T 99999-2026 工业智能网关技术规范\n"
            "5.2 冗余切换要求\n"
            "第 5.2 条要求主备链路故障检测时间不超过 50 毫秒，切换期间不得丢失已确认帧。\n"
            "附录 A 给出了实验室连续 72 小时温湿度循环测试流程与判定准则。"
        )
        raw_results = [
            {
                "url": "https://openstd.samr.gov.cn/bzgk/gb/standardDetails?hcno=SYNTHETIC01",
                "title": "GB/T 99999-2026 工业智能网关冗余切换 5.2 技术要求 正式标准规范全文",
                "content": "",  # < 80 chars -> metadata_only, higher title authority score
            },
            {
                "url": "https://openstd.samr.gov.cn/bzgk/gb/standardDetails?hcno=SYNTHETIC01&utm_source=repo&lang=zh",
                "title": "标准正文页",
                "content": body_text,  # >= 80 chars -> read_status == 'read'
            },
        ]
        self.assertEqual(
            _canonical_source_key({"url": raw_results[0]["url"]}),
            _canonical_source_key({"url": raw_results[1]["url"]}),
        )

        fake_search = MagicMock()
        fake_search.supports_deferred_fetch = False
        fake_search.supports_multi_query = False
        fake_search.search.return_value = raw_results

        fake_model = MagicMock()

        def answer_stub(_meeting, _question, reading_sources, **_kwargs):
            self.assertEqual(len(reading_sources), 1)
            src = reading_sources[0]
            self.assertEqual(src["read_status"], "read")
            return {
                "brief": {
                    "short_answer": "第 5.2 条要求主备链路故障检测时间不超过 50 毫秒。",
                    "key_points": [
                        {
                            "text": "主备链路故障检测时间不超过 50 毫秒。",
                            "kind": "fact",
                            "claim_indices": [1],
                        }
                    ],
                    "caveat": "需核对适用附录试验条件。",
                    "follow_up_questions": [],
                },
                "answer": "依据第 5.2 条原文，主备链路故障检测时间不超过 50 毫秒，切换期间不得丢失已确认帧。",
                "claims": [
                    {
                        "text": "主备链路故障检测时间不超过 50 毫秒。",
                        "source_id": src["id"],
                        "quote": "第 5.2 条要求主备链路故障检测时间不超过 50 毫秒，切换期间不得丢失已确认帧。",
                    }
                ],
                "uncertainty": [],
                "evidence_status": "supported",
            }

        fake_model.answer.side_effect = answer_stub
        researcher = Researcher(fake_search, fake_model)
        question = {
            "title": "GB/T 99999-2026 第 5.2 条对故障检测时间怎么规定？",
            "public_query": "GB/T 99999-2026 工业智能网关冗余切换 5.2",
            "public_query_origin": "owner",
            "evidence_need": "public",
            "original_target": {
                "kind": "standard",
                "identifier": "GB/T 99999-2026",
                "section": "5.2",
                "issuer": "",
                "document_title": "",
            },
        }
        result = researcher.run({"data_scope": "synthetic", "state": "ended"}, question, lambda _s: None)
        self.assertEqual(result["evidence_status"], "supported")
        self.assertEqual(len(result["sources"]), 1)
        winner = result["sources"][0]
        self.assertEqual(winner["url"], raw_results[1]["url"])
        self.assertEqual(winner["title"], "标准正文页")
        self.assertTrue(winner["content_hash"])
        self.assertEqual(result["claims"][0]["source_id"], winner["id"])

    def test_2_tracking_query_prefix_narrowing_case_preservation_and_same_key_value_order(self):
        # Distinct business keys starting with scm/spm (e.g. scmId) must remain 2 distinct URLs
        self.assertNotEqual(
            _prefetch_candidate_key({"url": "https://docs.example.com/item?scmId=1"}),
            _prefetch_candidate_key({"url": "https://docs.example.com/item?scmId=2"}),
        )
        # Same key repeated values must preserve original order (doc=1&doc=2 != doc=2&doc=1)
        self.assertEqual(_canonical_query_suffix("doc=1&doc=2"), "?doc=1&doc=2")
        self.assertEqual(_canonical_query_suffix("doc=2&doc=1"), "?doc=2&doc=1")
        self.assertNotEqual(
            _prefetch_candidate_key({"url": "https://docs.example.com/compare?doc=1&doc=2"}),
            _prefetch_candidate_key({"url": "https://docs.example.com/compare?doc=2&doc=1"}),
        )
        # Case-sensitive business keys must remain distinct (DocId=1 != docid=1)
        self.assertNotEqual(
            _prefetch_candidate_key({"url": "https://docs.example.com/view?DocId=1"}),
            _prefetch_candidate_key({"url": "https://docs.example.com/view?docid=1"}),
        )
        # Exact tracking keys (spm, scm) and tracking prefixes (utm_*, mtm_*, pk_*, hsa_*) collapse to 1 URL
        base_key = _prefetch_candidate_key({"url": "https://docs.example.com/spec?scmId=9&b=2&a=1"})
        tracked_key = _prefetch_candidate_key({
            "url": "https://docs.example.com/spec?a=1&utm_source=feed&spm=a2c4g.111&scm=201407&mtm_campaign=x&pk_kwd=y&hsa_acc=z&b=2&scmId=9"
        })
        self.assertEqual(base_key, tracked_key)


if __name__ == "__main__":
    unittest.main()
