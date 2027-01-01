"""Exercise Ask through Flask, private SQLite and the actual model transport."""

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

from live.workbench_contracts import NewMeeting, Utterance
from tests.loopback_http import LoopbackThreadingHTTPServer
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app


class CaptureModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = json.loads(value["messages"][1]["content"])
        self.server.calls.append(prompt)
        if hasattr(self.server, "payloads"):
            self.server.payloads.append(value)
        if self.server.on_call:
            reply = self.server.on_call(prompt)
        else:
            reply = self.reply(prompt)
        wire = json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    @staticmethod
    def reply(prompt):
        ref = next((u for u in reversed(prompt["utterances"]) if "最终" in u["quote"]), prompt["utterances"][-1])
        return {"status": "answered", "short_answer": ref["quote"], "evidence_ids": [ref["id"]]}


class AskIntegration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        provider = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        self.provider = provider
        provider.calls, provider.on_call = [], None
        threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(provider.server_close)
        self.addCleanup(provider.shutdown)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {
            "ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{provider.server_port}",
            "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible", "ZSJH_LIVE_MODEL_NAME": "ask-fixture",
            "ZSJH_LIVE_MODEL_API_KEY": "", "ZSJH_WB_MODEL_APPROVED": "true",
            "ZSJH_WB_SEARCH_APPROVED": "false", "ZSJH_WB_SEARCH_PROVIDER": "tavily",
            "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
            "ZSJH_LIVE_MODEL_USAGE_DB": str(self.root / "model-usage.sqlite3"),
        }).start()
        self.config = {"TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
                       "WORKBENCH_SETTINGS_PATH": self.root / "providers.json"}
        self.app = create_app(self.root / "state.sqlite", self.config)
        store = self.store = self.app.extensions["live_store"]
        store.seed(fixture=True)
        self.owner = store.authenticate("fixture-owner-0")
        self.wb = self.app.extensions["workbench"]
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.headers = {"Authorization": "Bearer fixture-owner-0"}
        self.old_quote = "梧桐验收口径最终按旧批次执行。历史摘录标识。"
        self.new_quote = "梧桐验收口径最终选同批复核，由周宁牵头。"
        self.old = self.meeting("梧桐春季评审", days=30, quote=self.old_quote)
        self.current = self.meeting("梧桐秋季评审", days=1, quote=self.new_quote)

    def meeting(self, title, *, days, quote, scope="synthetic"):
        mid = self.wb.create(self.owner, NewMeeting(title=title, data_scope=scope))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="first", text="梧桐验收口径最初建议按单次复核。"))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="last", text=quote))
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(created_at=time.time() - days * 86400, state="ended")
            self.wb._save(db, meeting)
        return mid

    def api(self, method, path, data=None, *, status=200, headers=None, app=None):
        response = (app or self.app).test_client().open("/live/v2/" + path, method=method,
            headers=self.headers if headers is None else headers, json=data)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def open_ask(self, mid=None):
        return self.api("POST", f"meetings/{mid or self.current}/ask/session", {}, status=201)["session_id"]

    def send(self, sid, *, mid=None, status=200, **body):
        return self.api("POST", f"meetings/{mid or self.current}/ask", {"session_id": sid, **body}, status=status)

    def show(self, sid, result, **kwargs):
        self.assertEqual(result["status"], "answered")
        self.assertNotIn("answer", result)
        return self.send(sid, turn_id=result["turn_id"], display=True, **kwargs)

    def history(self, sid):
        return self.send(sid, question="《梧桐春季评审》里，梧桐验收口径怎么定的？")

    def grant(self, allowed, mid=None):
        access = self.api("GET", "settings/memory/history")["recipient"]
        return self.api("PUT", f"settings/memory/history/{mid or self.old}",
                        {"allowed": allowed, "recipient_id": access["recipient_id"]})

    def open_global(self, mid=None):
        return self.api("POST", "ask/session", {"meeting_id": mid} if mid else {}, status=201)["session_id"]

    def open_workspace_from_meeting(self, mid):
        return self.api("POST", f"meetings/{mid}/ask/workspace-session", {}, status=201)["session_id"]

    def global_send(self, sid, *, status=200, app=None, **body):
        return self.api("POST", "ask", {"session_id": sid, **body}, status=status, app=app)

    def global_show(self, sid, result, **kwargs):
        self.assertEqual(result["status"], "answered")
        self.assertNotIn("answer", result)
        return self.global_send(sid, turn_id=result["turn_id"], display=True, **kwargs)

    def test_history_default_and_explicit_exclusion_do_not_grant_meeting_entry(self):
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", "settings/business-memory", {"recipient_id": recipient, "enabled": True,
                 "learn_completed": False, "allow_history_questions": True})
        self.assertEqual(self.provider.calls, [])
        question = "本场梧桐验收口径怎么定的？"
        workspace = self.open_global(self.current)
        self.global_show(workspace, self.global_send(workspace, question=question))
        self.api("PUT", f"settings/memory/history/{self.current}",
                 {"recipient_id": recipient, "allowed": False, "excluded": True})
        for sid in (workspace, self.open_global(), self.open_global(self.current)):
            turn = self.global_send(sid, question=question, scope_meeting_id=self.current)
            self.assertEqual(turn["status"], "local")
        self.assertEqual(len(self.provider.calls), 1)
        bound = self.open_workspace_from_meeting(self.current)
        self.global_show(bound, self.global_send(bound, question=question))
        self.assertEqual(len(self.provider.calls), 2)

    def test_selected_alternative_contacts_only_its_actual_service(self):
        alternative = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        alternative.calls, alternative.payloads, alternative.on_call = [], [], None
        threading.Thread(target=alternative.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(alternative.server_close)
        self.addCleanup(alternative.shutdown)
        settings = self.app.extensions["workbench_settings"]
        original = settings.current.model
        alt = original.model_copy(update={"base_url": f"http://127.0.0.1:{alternative.server_port}",
                                          "reasoning_effort": "low"})
        settings.model_profiles.append(alt)
        default, other = self.api("GET", "ask/models")["profiles"]
        self.assertNotEqual(default["name"], other["name"])
        self.grant(True, self.current)
        sid = self.open_workspace_from_meeting(self.current)
        question = "本场梧桐验收口径怎么定的？"
        selection = {"model_profile_id": other["id"], "model_profile_version": other["version"]}
        pending = self.global_send(sid, question=question, **selection)
        self.assertEqual(pending["status"], "approve")
        self.assertEqual(pending["recipient"]["base_url"], alt.base_url)
        result = self.global_send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"])
        self.global_show(sid, result)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(alternative.payloads[0]["reasoning_effort"], "low")
        pending = self.global_send(sid, question=question, **selection)
        settings.model_profiles[-1] = alt.model_copy(update={"api_key": "fixture-swapped-account"})
        invalid = self.global_send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        self.assertEqual(invalid["code"], "ask_model_changed")
        self.assertEqual(len(alternative.calls), 1)

    def test_global_default_uses_multiple_meetings_and_resumes_after_restart(self):
        self.grant(True, self.old)
        self.grant(True, self.current)
        sid = self.open_global()
        question = "梧桐验收口径怎么定的？"
        result = self.global_send(sid, question=question)
        sessions = self.api("GET", "ask/sessions")["sessions"]
        self.assertEqual([s["session_id"] for s in sessions], [sid])
        self.assertEqual(sessions[0]["pending_answer"], "ready")
        self.assertNotIn(question, json.dumps(sessions, ensure_ascii=False))
        pending = self.api("GET", f"ask/session/{sid}")
        self.assertEqual(pending["pending_answer"], {"turn_id": result["turn_id"], "status": "ready"})
        self.assertEqual(pending["turns"], [])
        self.assertNotIn(self.old_quote, json.dumps(pending, ensure_ascii=False))
        self.assertNotIn(self.new_quote, json.dumps(pending, ensure_ascii=False))
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._all(db, "wb_ask_turn"), [])
        self.assertEqual(len(self.provider.calls), 1)
        shown = self.global_show(sid, result)
        self.assertNotIn("pending_answer", self.api("GET", f"ask/session/{sid}"))
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual({meeting["meeting_id"] for meeting in shown["coverage"]}, {self.old, self.current})
        self.assertIsNone(shown["meeting_id"])
        restarted = create_app(self.root / "state.sqlite", self.config)
        runtime = WorkbenchRuntime.configured(restarted.extensions["workbench"])
        self.addCleanup(runtime.close)
        history = self.api("GET", f"ask/session/{sid}", app=restarted)
        self.assertEqual(history["turns"], [{"question": question, **shown}])
        self.assertEqual(self.api("GET", "ask/sessions", app=restarted)["sessions"][0]["session_id"], sid)
        reply = self.global_send(sid, question="那谁负责？", app=restarted)
        self.global_show(sid, reply, app=restarted)
        self.assertEqual(self.provider.calls[-1]["topic_from_user"], question)
        self.assertNotIn("previous_turns", self.provider.calls[-1])
        utterances = self.provider.calls[-1]["utterances"]
        self.assertEqual({u["source_label"] for u in utterances}, {"会议1", "会议2"})
        self.assertTrue(all("meeting_title" not in u and "meeting_date" not in u for u in utterances))
        self.assertTrue({self.old_quote, self.new_quote}.issubset(u["quote"] for u in utterances))

    def test_workspace_session_resumes_after_restart(self):
        sid = self.open_workspace_from_meeting(self.current)
        shown = self.global_show(sid, self.global_send(sid, question="本场梧桐验收口径怎么定的？"))
        restarted = create_app(self.root / "state.sqlite", self.config)
        runtime = WorkbenchRuntime.configured(restarted.extensions["workbench"])
        self.addCleanup(runtime.close)
        history = self.api("GET", f"ask/session/{sid}", app=restarted)
        self.assertEqual(history["meeting_id"], self.current)
        self.assertEqual(history["turns"], [{"question": "本场梧桐验收口径怎么定的？", **shown}])

    def test_answer_feedback_uses_the_actual_cross_meeting_source(self):
        self.grant(True, self.old)
        sid = self.open_workspace_from_meeting(self.current)
        shown = self.global_show(sid, self.global_send(
            sid, question="《梧桐春季评审》里，梧桐验收口径怎么定的？"))
        self.assertEqual(shown["source_meeting_id"], self.old)
        self.api("POST", f"meetings/{self.current}/memory-feedback", {
            "surface": "answer", "key": "order", "value": "decision_first",
            "session_id": sid, "turn_id": shown["turn_id"], "source_meeting_id": self.old,
        })
        with self.store.transaction() as db:
            state = self.store._get(db, "wb_memory_preferences", self.owner["project_id"])
        self.assertEqual(set(state["signals"]["order"]), {self.old})

    def test_global_date_question_sends_dates_without_unmentioned_titles(self):
        self.grant(True, self.old)
        self.grant(True, self.current)
        sid = self.open_global()
        result = self.global_send(sid, question="梧桐验收口径是在哪天定的？")
        shown = self.global_show(sid, result)
        utterances = self.provider.calls[-1]["utterances"]
        self.assertEqual({u["meeting_date"] for u in utterances},
                         {meeting["date"] for meeting in shown["coverage"]})
        self.assertTrue(all("meeting_title" not in u for u in utterances))

    def test_built_in_playback_is_not_a_meeting_evidence_source(self):
        mid = self.api("POST", "meetings", {"title": "千帆演示回看", "data_scope": "synthetic"}, status=201)["id"]
        self.api("POST", f"meetings/{mid}/demo", {})
        ask = self.wb.meeting_ask
        recipient = ask.current_recipient()["recipient_id"]
        for ended in (False, True):
            if ended:
                self.wb.control(self.owner, mid, "end")
            with self.store.read_transaction() as db:
                self.assertNotIn("千帆演示回看", ask.evidence.readable_meeting_titles(db, self.owner["project_id"]))
                self.assertNotIn(mid, [m["id"] for m in ask.evidence._readable_meetings(db, self.owner["project_id"])])
                self.assertEqual(ask._history_policy(db, self.owner, mid, recipient)[1:], (False, True))
            self.api("POST", "ask/session", {"meeting_id": mid}, status=409)
            for path in ("session", "workspace-session"):
                self.api("POST", f"meetings/{mid}/ask/{path}", {}, status=409)
            self.global_send(self.open_global(), scope_meeting_id=mid,
                             question="工作流和智能体的区别是什么？", status=409)
        self.assertFalse(self.provider.calls)

    def test_old_one_time_prompt_cannot_send_playback_in_global_or_cross_meeting_ask(self):
        # Simulate a saved approval issued by the prior build, where playback
        # could be returned as a candidate and not be explicitly excluded.
        sid, local = self.open_global(), self.open_ask()
        global_prompt = self.global_send(sid, question="《梧桐春季评审》里，梧桐验收口径怎么定的？")
        cross_prompt = self.history(local)
        self.assertEqual((global_prompt["status"], cross_prompt["status"]), ("approve", "approve"))
        with self.store.transaction() as db:
            prior = self.store._get(db, "wb_meeting", self.old)
            self.wb._save(db, {**prior, "mode": "demo"})
        for send, session_id, prompt in ((self.global_send, sid, global_prompt), (self.send, local, cross_prompt)):
            with self.subTest(scope=send.__name__):
                send(session_id, turn_id=prompt["turn_id"], approval_id=prompt["approval_id"], status=409)
        self.assertFalse(self.provider.calls)

    def test_global_partial_or_exact_one_time_disclosure(self):
        self.grant(True, self.current)
        sid = self.open_global()
        compare = "比较《梧桐春季评审》和《梧桐秋季评审》的验收口径"
        pending = self.global_send(sid, question=compare)
        self.assertEqual(pending["status"], "approve")
        self.assertTrue(pending["can_use_available"])
        self.assertEqual([m["meeting_id"] for m in pending["meetings"]], [self.old])
        self.assertEqual(self.provider.calls, [])
        partial = self.global_send(sid, turn_id=pending["turn_id"], use_available=True)
        shown = self.global_show(sid, partial)
        self.assertEqual([m["meeting_id"] for m in shown["coverage"]], [self.current])
        self.assertNotIn(self.old_quote, json.dumps(self.provider.calls[-1], ensure_ascii=False))
        self.global_send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        pending = self.global_send(sid, question=compare)
        allowed = self.global_send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"])
        shown = self.global_show(sid, allowed)
        self.assertEqual({m["meeting_id"] for m in shown["coverage"]}, {self.old, self.current})
        transmitted = [u["quote"] for u in self.provider.calls[-1]["utterances"]
                       if u["meeting_title"] == "梧桐春季评审"]
        self.assertEqual(transmitted, [u["text"] for u in pending["citations"]])
        followup = self.global_send(sid, question="那谁负责？")
        self.assertEqual(followup["status"], "approve")
        self.assertEqual(len(self.provider.calls), 2)

    def test_global_no_permission_or_unselected_restricted_query_sends_nothing(self):
        sid = self.open_global()
        pending = self.global_send(sid, question="《梧桐春季评审》的验收口径怎么定的？")
        self.assertFalse(pending["can_use_available"])
        result = self.global_send(sid, turn_id=pending["turn_id"], use_available=True)
        self.assertEqual(result["status"], "local")
        self.grant(True, self.old)
        result = self.global_send(sid, question="不要查《梧桐春季评审》的验收，本场怎么定？")
        self.assertEqual(result["status"], "local")
        self.assertEqual(self.provider.calls, [])

    def test_global_general_overview_locally_shortlists_recent_meetings(self):
        sid = self.open_global()
        result = self.global_send(sid, question="把最近几场会议的主要决定和行动项汇总一下。")
        self.assertEqual(result["status"], "approve")
        self.assertEqual({m["meeting_id"] for m in result["meetings"]}, {self.old, self.current})
        self.assertEqual(self.provider.calls, [])

    def test_global_scoped_question_does_not_implicitly_widen_or_inherit_other_scope(self):
        self.grant(True, self.old)
        sid = self.open_workspace_from_meeting(self.current)
        shown = self.global_show(sid, self.global_send(sid, question="本场梧桐验收口径有什么变化？"))
        self.assertEqual(shown["source_meeting_id"], self.current)
        self.assertEqual(shown["answer"], self.new_quote)
        reply = self.global_send(sid, question="那谁负责？", scope_meeting_id=self.old)
        switched = self.global_show(sid, reply)
        self.assertEqual(switched["meeting_id"], self.old)
        self.assertTrue(switched["scope_explicit"])
        self.assertEqual(switched["source_meeting_id"], self.old)
        sent = self.provider.calls[-1]
        self.assertNotIn("topic_from_user", sent)
        self.assertNotIn("previous_turns", sent)
        self.assertNotIn(self.new_quote, json.dumps(sent, ensure_ascii=False))
        compare = "比较《梧桐春季评审》和《梧桐秋季评审》的验收口径"
        fixed = self.global_send(sid, question=compare, scope_meeting_id=self.old)
        self.assertEqual(fixed["status"], "local")
        self.assertIn("全部会议", fixed["answer"])
        self.assertEqual(len(self.provider.calls), 2)

    def test_global_one_time_approval_refuses_concurrent_reuse(self):
        sid = self.open_global()
        pending = self.global_send(sid, question="《梧桐春季评审》的验收口径怎么定的？")
        entered, release = threading.Event(), threading.Event()
        finished = []

        def capture(prompt):
            entered.set()
            release.wait(4)
            return CaptureModel.reply(prompt)

        self.provider.on_call = capture
        approval = {"turn_id": pending["turn_id"], "approval_id": pending["approval_id"]}
        worker = threading.Thread(target=lambda: finished.append(self.global_send(sid, **approval)), daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(4))
            self.global_send(sid, status=409, **approval)
        finally:
            release.set()
            worker.join(4)
        self.assertEqual(len(finished), 1)
        self.global_show(sid, finished[0])
        self.assertEqual(len(self.provider.calls), 1)

    def test_global_revocation_allows_local_history_but_prevents_followup_disclosure(self):
        self.grant(True, self.old)
        sid = self.open_global()
        question = "《梧桐春季评审》的验收口径怎么定的？"
        shown = self.global_show(sid, self.global_send(sid, question=question))
        self.grant(False, self.old)
        self.assertEqual(self.api("GET", f"ask/session/{sid}")["turns"][0]["answer"], self.old_quote)
        self.assertEqual(self.global_send(sid, turn_id=shown["turn_id"], display=True)["answer"], self.old_quote)
        self.assertEqual(self.global_send(sid, question="那谁负责？")["status"], "approve")
        self.assertEqual(len(self.provider.calls), 1)
        self.grant(True, self.old)
        result = self.global_send(sid, question=question)
        self.grant(False, self.old)
        self.global_send(sid, turn_id=result["turn_id"], display=True, status=409)
        self.assertEqual(len(self.api("GET", f"ask/session/{sid}")["turns"]), 1)

    def test_global_multisource_revocation_stops_format_correction(self):
        self.grant(True, self.old)
        self.grant(True, self.current)
        sid = self.open_global()

        def invalid_reply(_):
            self.grant(False, self.old)
            return {"status": "answered", "short_answer": self.new_quote, "evidence_ids": [999]}

        self.provider.on_call = invalid_reply
        response = self.global_send(sid, question="比较《梧桐春季评审》和《梧桐秋季评审》的验收口径", status=409)
        self.assertIn("授权", response["error"])
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.api("GET", f"ask/session/{sid}")["turns"], [])

    def test_global_delete_purges_mixed_answer_even_if_file_cleanup_fails(self):
        self.grant(True, self.old)
        sid = self.open_workspace_from_meeting(self.current)
        first = self.global_send(sid, question="本场验收口径怎么定的？")
        self.global_show(sid, first)
        mixed = self.global_send(sid, question="比较《梧桐春季评审》和《梧桐秋季评审》的验收口径")
        self.global_show(sid, mixed)
        with patch("live.workbench.shutil.rmtree", side_effect=PermissionError):
            self.api("DELETE", f"meetings/{self.old}", {"confirmation": self.old}, status=409)
        history = self.api("GET", f"ask/session/{sid}")["turns"]
        self.assertEqual(history[0]["answer"], self.new_quote)
        self.assertEqual(history[1]["status"], "forgotten")
        self.assertEqual(history[1]["coverage"], [])
        with self.store.transaction() as db:
            row = self.store._get(db, "wb_ask_turn", sid + ":" + mixed["turn_id"])
            self.assertEqual(row["answer"], "")
            self.assertEqual(row["provenance"], [])

    def test_global_revision_hides_local_answer_and_clear_fences_late_reply(self):
        sid = self.open_workspace_from_meeting(self.current)
        shown = self.global_show(sid, self.global_send(sid, question="本场验收口径？"))
        with self.store.transaction() as db:
            key = f"{self.current}:manual:{self.owner['id']}:last"
            segment = self.store._get(db, "wb_segment", key)
            self.store._put(db, "wb_segment", key, {**segment, "revision": 2, "text": "最终改用另一方案。"})
        old = self.api("GET", f"ask/session/{sid}")["turns"][0]
        self.assertEqual(old["status"], "forgotten")
        self.assertNotIn(shown["answer"], old["answer"])

        def clear_on_call(prompt):
            self.api("DELETE", f"ask/session/{sid}", {})
            return CaptureModel.reply(prompt)

        self.provider.on_call = clear_on_call
        closed = self.global_send(sid, question="那谁负责？", status=409)
        self.assertEqual(closed["code"], "ask_session_closed")
        self.api("GET", f"ask/session/{sid}", status=409)
        self.assertEqual(self.api("GET", "ask/sessions")["sessions"], [])
        with self.store.transaction() as db:
            self.assertEqual(self.store._all(db, "wb_ask_turn"), [])

    def test_disputed_phrase_and_followup_stay_local_and_reopening_checks_grant(self):
        with self.store.transaction() as db:
            key = f"{self.old}:manual:{self.owner['id']}:last"
            segment = self.store._get(db, "wb_segment", key)
            self.store._put(db, "wb_segment", key, {**segment, "revision": 2, "transcript_disputed": True,
                "text": "梧桐验收口径是否支持风铃模式还不清楚。", "relisten_alternative": "明确支持风铃模式。"})
        self.grant(True)
        sid = self.open_global(self.old)
        local = self.global_send(sid, question="风铃模式最终支持吗？")
        self.assertEqual(local["status"], "local")
        self.assertTrue(local["citations"][0]["transcript_disputed"])
        self.assertEqual(local["citations"][0]["text"], "")
        self.assertNotIn("明确支持", str(local))
        self.assertEqual(self.api("GET", f"ask/session/{sid}")["turns"][0]["status"], "local")
        followup = self.global_send(sid, question="那具体怎么做？")
        self.assertEqual(followup["status"], "local")
        self.assertFalse(self.provider.calls)
        self.grant(False)
        restored = self.api("GET", f"ask/session/{sid}")["turns"][0]
        self.assertEqual(restored["status"], "forgotten")
        self.assertEqual(restored["citations"], [])

    def test_global_answer_keeps_specific_evidence_when_another_meeting_shares_only_a_label(self):
        disputed = "QAJC 接口甲的校验方式没有确定。"
        confirmed = "QAJC 接口乙的缓存清理最终定为每天一次。"
        with self.store.transaction() as db:
            for mid, text in ((self.old, disputed), (self.current, confirmed)):
                key = f"{mid}:manual:{self.owner['id']}:last"
                segment = self.store._get(db, "wb_segment", key)
                self.store._put(db, "wb_segment", key, {**segment, "text": text,
                    "transcript_disputed": mid == self.old})
        self.grant(True, self.old)
        self.grant(True, self.current)
        sid = self.open_global()
        shown = self.global_show(sid, self.global_send(sid, question="QAJC 接口乙的缓存清理怎么定的？"))
        self.assertEqual(shown["answer"], confirmed)
        self.assertNotIn(disputed, json.dumps(self.provider.calls, ensure_ascii=False))

    def test_single_meeting_answer_can_use_a_separate_undisputed_decision(self):
        disputed = "QAJC 接口甲的校验方式没有确定。"
        confirmed = "QAJC 接口乙的缓存清理最终定为每天一次。"
        with self.store.transaction() as db:
            for label, text in (("first", disputed), ("last", confirmed)):
                key = f"{self.current}:manual:{self.owner['id']}:{label}"
                segment = self.store._get(db, "wb_segment", key)
                self.store._put(db, "wb_segment", key, {**segment, "text": text,
                    "transcript_disputed": label == "first"})
        sid = self.open_workspace_from_meeting(self.current)
        question = "QAJC 接口乙的缓存清理怎么定的？"
        self.assertEqual(self.global_show(sid, self.global_send(sid, question=question))["answer"], confirmed)
        local_sid = self.open_ask()
        self.assertEqual(self.show(local_sid, self.send(local_sid, question=question))["answer"], confirmed)
        self.assertNotIn(disputed, json.dumps(self.provider.calls, ensure_ascii=False))

    def test_local_evidence_and_session_isolation(self):
        sid = self.open_ask()
        result = self.show(sid, self.send(sid, question="梧桐验收口径怎么定的？"))
        self.assertEqual(result["answer"], self.new_quote)
        cite = result["citations"][0]
        self.assertEqual((cite["meeting_id"], cite["segment_id"], cite["revision"]),
                         (self.current, f"manual:{self.owner['id']}:last", 1))
        self.assertNotIn(self.old_quote, json.dumps(self.provider.calls[0], ensure_ascii=False))
        second = self.open_ask(self.old)
        self.show(second, self.send(second, mid=self.old, question="这场验收怎么定的？"), mid=self.old)
        self.show(sid, self.send(sid, question="那谁来牵头？"))
        self.assertEqual(self.provider.calls[-1]["previous_turns"][0]["answer"], self.new_quote)
        self.send(sid, mid=self.old, question="本场怎么定的？", status=409)
        self.api("DELETE", f"meetings/{self.current}/ask/session/{sid}", {})
        self.send(sid, question="那谁来牵头？", status=409)
        fresh = self.open_ask()
        self.show(fresh, self.send(fresh, question="那谁来牵头？"))
        self.assertNotIn("previous_turns", self.provider.calls[-1])

    def test_exact_preview_is_required_and_one_time_is_single_use(self):
        sid = self.open_ask()
        pending = self.history(sid)
        self.assertEqual(pending["status"], "approve")
        self.assertEqual(self.provider.calls, [])
        received = self.show(sid, self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"]))
        self.assertEqual(received["answer"], self.old_quote)
        self.assertEqual([u["quote"] for u in self.provider.calls[-1]["utterances"]], [
            u["text"] for u in pending["citations"]])
        self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        followup = self.send(sid, question="那谁来牵头？")
        self.assertEqual(followup["status"], "approve")
        self.assertEqual(len(self.provider.calls), 1)

    def test_cancelled_preview_cannot_be_used(self):
        sid = self.open_ask()
        pending = self.history(sid)
        cancelled = self.send(sid, turn_id=pending["turn_id"], cancel=True)
        self.assertEqual(cancelled["status"], "cancelled")
        self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        self.assertEqual(self.provider.calls, [])

    def test_negated_or_incidental_history_words_do_not_send_historical_evidence(self):
        sid = self.open_ask()
        self.grant(True)
        for question in ("不用查《梧桐春季评审》的验收，本场梧桐口径怎么定？",
                         "提交失败后要上传上次生成的配置吗？"):
            result = self.show(sid, self.send(sid, question=question))
            self.assertEqual(result["source_meeting_id"], self.current)
        wire = json.dumps(self.provider.calls, ensure_ascii=False)
        self.assertNotIn(self.old_quote, wire)

    def test_ambiguity_has_no_provider_requests(self):
        second = self.meeting("梧桐冬季评审", days=6, quote=self.old_quote)
        sid = self.open_ask()
        result = self.send(sid, question="上次梧桐验收口径怎么定的？")
        self.assertEqual(result["status"], "choose")
        self.assertEqual({m["meeting_id"] for m in result["candidates"]}, {self.old, second})
        self.assertEqual(self.provider.calls, [])
        self.send(sid, turn_id=result["turn_id"], meeting_id=self.current, status=409)
        pending = self.send(sid, turn_id=result["turn_id"], meeting_id=self.old)
        self.assertEqual(pending["status"], "approve")
        self.assertEqual(self.provider.calls, [])
        self.api("DELETE", f"meetings/{second}", {"confirmation": second})
        answered = self.show(sid, self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"]))
        self.assertEqual(answered["source_meeting_id"], self.old)

    def test_revocation_quarantines_answer_and_historical_context(self):
        sid = self.open_ask()
        self.grant(True)
        saved = self.show(sid, self.history(sid))
        self.assertEqual(saved["answer"], self.old_quote)
        self.grant(False)
        self.send(sid, turn_id=saved["turn_id"], display=True, status=409)
        self.assertEqual(self.send(sid, question="那谁来牵头？")["status"], "approve")
        self.show(sid, self.send(sid, question="本场的验收口径怎么定的？"))
        wire = json.dumps(self.provider.calls[-1], ensure_ascii=False)
        self.assertNotIn(self.old_quote, wire)
        self.assertNotIn("previous_turns", wire)

    def test_unanswered_topic_breaks_old_history_scope(self):
        origin = self.wb.create(self.owner, NewMeeting(title="待录入验收信息", data_scope="synthetic"))["id"]
        sid = self.open_ask(origin)
        self.grant(True)
        question = "《梧桐春季评审》里，梧桐验收口径怎么定的？"
        saved = self.send(sid, mid=origin, question=question)
        self.show(sid, saved, mid=origin)
        outcome = self.send(sid, mid=origin, question="本场的上线安排是什么？")
        self.assertEqual(outcome["status"], "local")
        followup = self.send(sid, mid=origin, question="那谁来牵头？")
        self.assertEqual(followup["status"], "local")
        self.assertEqual(followup["source_meeting_id"], origin)
        self.assertEqual(len(self.provider.calls), 1)

    def test_history_followup_sends_user_topic_without_old_answer(self):
        sid = self.open_ask()
        self.grant(True)
        self.show(sid, self.history(sid))
        self.show(sid, self.send(sid, question="那谁来牵头？"))
        self.assertIn("梧桐验收口径", self.provider.calls[-1]["topic_from_user"])
        self.assertNotIn("previous_turns", self.provider.calls[-1])

    def test_explicit_new_topic_does_not_inherit_a_preapproved_history_meeting(self):
        self.grant(True)
        for question in ("这个报销流程是谁负责的？", "那如果改问财务报销流程，谁负责？"):
            with self.subTest(question=question):
                sid = self.open_ask()
                self.show(sid, self.history(sid))
                reply = self.show(sid, self.send(sid, question=question))
                self.assertEqual(reply["source_meeting_id"], self.current)
                sent = self.provider.calls[-1]
                self.assertNotIn("topic_from_user", sent)
                self.assertNotIn("previous_turns", sent)
                self.assertNotIn(self.old_quote, [u["quote"] for u in sent["utterances"]])

    def test_revoke_after_reservation_prevents_transport_and_releases_quota(self):
        sid = self.open_ask()
        self.grant(True)
        budget = self.runtime.model.budget
        reserve = budget.reserve

        def revoke_at_reservation():
            result = reserve()
            self.grant(False)
            return result

        with patch.object(budget, "reserve", side_effect=revoke_at_reservation):
            result = self.send(sid, question="《梧桐春季评审》的验收口径？", status=409)
        self.assertIn("授权", result["error"])
        self.assertEqual(self.provider.calls, [])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_history_grant'").fetchone()[0], 1)
        with sqlite3.connect(budget.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_revoke_during_invalid_reply_prevents_correction(self):
        sid = self.open_ask()
        self.grant(True)

        def invalid_reply(_):
            self.grant(False)
            return {"status": "answered", "short_answer": self.old_quote, "evidence_ids": [999]}

        self.provider.on_call = invalid_reply
        self.send(sid, question="《梧桐春季评审》的验收口径？", status=409)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertNotIn("previous_response", self.provider.calls[0])

    def test_revoked_unshown_result_is_never_returned(self):
        sid = self.open_ask()
        self.grant(True)
        result = self.history(sid)
        self.assertNotIn("answer", result)
        self.grant(False)
        response = self.send(sid, turn_id=result["turn_id"], display=True, status=409)
        self.assertNotIn(self.old_quote, json.dumps(response, ensure_ascii=False))

    def test_revision_and_deletion_invalidate_preview(self):
        sid = self.open_ask()
        pending = self.history(sid)
        with self.store.transaction() as db:
            key = f"{self.old}:manual:{self.owner['id']}:last"
            segment = self.store._get(db, "wb_segment", key)
            self.store._put(db, "wb_segment", key, {**segment, "revision": 2, "text": "验收另行决定。"})
        self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        self.assertEqual(self.provider.calls, [])
        pending = self.history(sid)
        self.grant(True)
        self.api("DELETE", f"meetings/{self.old}", {"confirmation": self.old})
        self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        self.assertEqual(self.provider.calls, [])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_history_grant'").fetchone()[0], 0)

    def test_same_url_account_change_invalidates_grant_and_pending(self):
        sid = self.open_ask()
        pending = self.history(sid)
        before = self.api("GET", "settings/memory/history")["recipient"]
        self.grant(True)
        settings = self.wb.provider_settings.current
        self.api("PUT", "settings", {"revision": settings.revision,
            "model": {**settings.model.model_dump(), "api_key": "different-fixture-account"},
            "search": settings.search.model_dump()})
        access = self.api("GET", "settings/memory/history")
        self.assertEqual(before["base_url"], access["recipient"]["base_url"])
        self.assertNotEqual(before["recipient_id"], access["recipient"]["recipient_id"])
        self.assertFalse(next(m for m in access["meetings"] if m["meeting_id"] == self.old)["allowed"])
        self.send(sid, turn_id=pending["turn_id"], approval_id=pending["approval_id"], status=409)
        self.assertEqual(self.provider.calls, [])

    def test_real_meeting_consent_cannot_be_rebound_by_opening_a_session(self):
        mid = self.meeting("模型接收方测试", days=0, quote=self.new_quote, scope="real")
        sid = self.open_workspace_from_meeting(mid)
        question = "本场验收口径怎么定的？"
        self.global_show(sid, self.global_send(sid, question=question))
        before = self.wb.provider_settings.current
        self.api("PUT", "settings", {"revision": before.revision,
            "model": {**before.model.model_dump(), "api_key": "fixture-replacement-account"},
            "search": before.search.model_dump()})
        legacy = self.open_ask(mid)
        self.send(legacy, mid=mid, status=403, question=question)
        for workspace in (sid, self.open_workspace_from_meeting(mid)):
            self.assertEqual(self.global_send(workspace, question=question)["status"], "approve")
        self.assertEqual(len(self.provider.calls), 1)
        recipient = self.api("GET", "home")["capabilities"]["model_consent"]
        self.api("POST", f"meetings/{mid}/permissions", {"model": True, "model_recipient": recipient["recipient_id"]})
        new_sid = self.open_workspace_from_meeting(mid)
        self.global_show(new_sid, self.global_send(new_sid, question=question))
        self.assertEqual(len(self.provider.calls), 2)

    def test_transcript_revision_clears_the_saved_answer_content(self):
        sid = self.open_workspace_from_meeting(self.current)
        answer = self.global_show(sid, self.global_send(sid, question="本场验收口径？"))
        self.assertTrue(answer["citations"])
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", self.current)
            self.wb._save(db, {**meeting, "ended_at": time.time()})
        self.wb.utterance(self.owner, self.current, Utterance(segment_id="last", revision=2, text="修改后的口径。"))
        with self.store.transaction() as db:
            saved = self.store._all(db, "wb_ask_turn")[0]
        self.assertEqual(saved["status"], "forgotten")
        self.assertEqual(saved["answer"], "")
        self.assertEqual(saved["citations"], [])
        self.assertEqual(saved["provenance"], [])

    def test_restart_retains_grant_but_drops_temporary_session(self):
        sid = self.open_ask()
        self.grant(True)
        restarted = create_app(self.root / "state.sqlite", self.config)
        state = self.api("GET", "settings/memory/history", app=restarted)
        self.assertTrue(next(m for m in state["meetings"] if m["meeting_id"] == self.old)["allowed"])
        self.api("POST", f"meetings/{self.current}/ask", {"session_id": sid, "question": "再问一次"},
                 app=restarted, status=409)

    def test_mutation_boundary_and_per_meeting_model_consent(self):
        self.api("POST", f"meetings/{self.current}/ask/session", {},
                 headers={**self.headers, "Origin": "https://example.invalid"}, status=403)
        self.api("POST", f"meetings/{self.current}/ask/session", {},
                 headers={"Authorization": "Bearer fixture-member-1"}, status=403)
        actual = self.meeting("真实模式测试", days=0, quote=self.new_quote, scope="real")
        # Disable the consent automatically applied when its owner created this fixture.
        self.api("POST", f"meetings/{actual}/permissions", {"model": False})
        sid = self.open_ask(actual)
        self.send(sid, mid=actual, question="本场口径？", status=403)
        self.assertEqual(self.provider.calls, [])

    def test_clear_while_service_is_processing_drops_its_answer(self):
        sid = self.open_ask()

        def clear_on_call(prompt):
            self.api("DELETE", f"meetings/{self.current}/ask/session/{sid}", {})
            return CaptureModel.reply(prompt)

        self.provider.on_call = clear_on_call
        result = self.send(sid, question="梧桐验收口径？", status=409)
        self.assertEqual(result["code"], "ask_session_closed")
        self.assertEqual(len(self.provider.calls), 1)

    def _seed_v10_memory_meeting(self, title, quote, entry_payload):
        mid = self.meeting(title, days=5, quote=quote)
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", "settings/business-memory", {
            "recipient_id": recipient, "enabled": True, "learn_completed": False, "allow_history_questions": True,
        })
        self.wb.business_memory.backfill(self.owner, recipient, [mid])
        self.grant(True, mid=mid)
        work = self.wb.business_memory.claim(self.runtime.principals()[0], recipient)
        self.assertEqual(work["meeting_id"], mid)
        self.wb.business_memory.check_work(self.runtime.principals()[0], work, recipient, dispatch=True)
        from live.workbench_runtime import LearningQuote, direct_learning_entries
        ev = {idx: LearningQuote(id=seg["id"], quote=seg["text"], offset=0)
              for idx, seg in enumerate(work["segments"], 1)}
        # Attach evidence to the matching transcript segment containing `quote`.
        target_idx = next(idx for idx, seg in enumerate(work["segments"], 1) if quote in seg["text"])
        raw = {"entries": [{**entry_payload, "evidence_ids": [target_idx]}]}
        parsed = direct_learning_entries(raw, ev)
        self.assertTrue(self.wb.business_memory.finish(self.runtime.principals()[0], work, recipient, reviewed=parsed))
        return mid, recipient

    def test_rule_and_verification_memory_anchors_respect_scope_and_revocation(self):
        raw_transcript = "苍山节点最终约定每次冷启后等待三十秒再探测健康端口。"
        rule_mid, recipient = self._seed_v10_memory_meeting(
            "苍山稳定性专题会",
            raw_transcript,
            {
                "kind": "rule", "subject": "苍山节点", "key": "就绪保护窗口",
                "text": "苍山节点最终约定每次冷启后等待三十秒再探测健康端口，即保护窗口策略。",
                "aliases": ["保护窗口"], "scope": "冷启后", "confidence": "explicit", "change": "new",
            },
        )
        other_mid = self.meeting("不相干会议", days=2, quote="这是另一场完全无关的测试内容。")
        sid = self.open_global()
        self.provider.calls.clear()

        # Question paraphrases the memory (`就绪保护窗口`) without containing transcript/title words (`苍山`/`冷启`/`健康端口`).
        reply = self.global_send(sid, question="就绪保护窗口策略怎么定？")
        shown = self.global_show(sid, reply)
        self.assertEqual(shown["status"], "answered")
        self.assertTrue(any(c["meeting_id"] == rule_mid for c in shown["citations"]))
        # Only raw transcript quotes are sent to LLM — never freeform memory prose (`即保护窗口策略`).
        sent_quotes = [u["quote"] for u in self.provider.calls[-1]["utterances"]]
        self.assertIn(raw_transcript, sent_quotes)
        self.assertNotIn("即保护窗口策略", json.dumps(self.provider.calls[-1], ensure_ascii=False))

        # Single-meeting scope isolation: asking within `other_mid` never pulls `rule_mid` anchors.
        self.provider.calls.clear()
        scoped_sid = self.open_global(other_mid)
        scoped_reply = self.global_send(scoped_sid, scope_meeting_id=other_mid, question="就绪保护窗口策略怎么定？")
        if scoped_reply["status"] == "answered":
            self.assertTrue(all(u["quote"] != raw_transcript for u in self.provider.calls[-1]["utterances"]))

        # Revoking history permission immediately blocks the memory anchor.
        self.provider.calls.clear()
        self.grant(False, mid=rule_mid)
        revoked = self.global_send(sid, question="就绪保护窗口策略怎么定？")
        self.assertEqual(revoked["status"], "local")
        self.assertEqual(self.provider.calls, [])

        # Re-grant, then exclude from memory learning -> anchor stops working as well.
        self.grant(True, mid=rule_mid)
        self.api("PUT", f"settings/business-memory/meetings/{rule_mid}", {"excluded": True})
        excluded_res = self.global_send(sid, question="就绪保护窗口策略怎么定？")
        self.assertEqual(excluded_res["status"], "local")

    def test_twenty_question_paired_eval_net_recall_gain_with_zero_regression(self):
        # Seed ended meetings with learned term, rule, and verification memories where query terms diverge cleanly.
        _, recipient = self._seed_v10_memory_meeting(
            "术语定义讨论",
            "海棠研发术语会上规定红线触发值指的就是半开态失败率。",
            {
                "kind": "term", "subject": "海棠网关", "key": "半开态失败率",
                "text": "红线触发值就是半开态失败率。",
                "aliases": ["红线触发值"], "confidence": "explicit", "change": "new",
            },
        )
        m_term, _ = self._seed_v10_memory_meeting(
            "熔断策略评审",
            "异常统计严格以半开态失败率为准，不计入历史超时累计。",
            {
                "kind": "rule", "subject": "半开态失败率", "key": "熔断统计标准",
                "text": "异常统计以半开态失败率为准，不计入历史超时累计。",
                "aliases": [], "confidence": "explicit", "change": "new",
            },
        )
        m_rule, _ = self._seed_v10_memory_meeting(
            "雪峰发布规范会",
            "雪峰引擎最终决定采用双活切换，由高明负责发布窗口值守。",
            {
                "kind": "rule", "subject": "雪峰引擎", "key": "高可用切流路线",
                "text": "雪峰引擎的高可用切流路线采用双活切换模式，由高明值守。",
                "aliases": ["容灾切流口径"], "confidence": "explicit", "change": "new",
            },
        )
        m_verif, _ = self._seed_v10_memory_meeting(
            "赤水交付验收会",
            "赤水集群交付核验时按连续三轮全量压测无丢包且延迟平稳作为通过依据。",
            {
                "kind": "verification", "subject": "赤水集群", "key": "交付查验标准",
                "text": "赤水集群最终查验标准是连续三轮全量压测无丢包且延迟平稳。",
                "aliases": ["出厂试炼要求"], "confidence": "explicit", "change": "new",
            },
        )

        # 20 paired prompts: 5 term-paraphrase, 6 rule-paraphrase, 5 verification-paraphrase,
        # 2 direct lexical baseline (already hit without memory), 2 negative controls (must stay local).
        suite = [
            *(("term", q, True, m_term) for q in (
                "红线触发值是怎么算的？",
                "红线触发值统计口径包括超时累计吗？",
                "红线触发值具体指哪项指标？",
                "触发熔断的红线触发值怎么计算？",
                "红线触发值算不算历史超时？",
            )),
            *(("rule", q, True, m_rule) for q in (
                "高可用切流路线怎么定下来的？",
                "高可用切流路线采用什么模式？",
                "高可用切流路线由谁负责值守？",
                "高可用切流路线是谁敲定的？",
                "高可用切流路线目前怎么走？",
                "线上高可用切流路线定成啥了？",
            )),
            *(("verification", q, True, m_verif) for q in (
                "交付查验标准是什么？",
                "交付查验标准有哪些通过条件？",
                "交付查验标准怎么核实？",
                "交付查验标准怎么判通过？",
                "交付查验标准最终要求什么？",
            )),
            ("direct", "异常统计严格以什么为准，计入历史超时吗？", True, m_term),
            ("direct", "雪峰引擎最终决定怎么切流？", True, m_rule),
            ("negative", "明天广州天气预报怎么样？", False, None),
            ("negative", "食堂午饭几点开餐？", False, None),
        ]
        self.assertEqual(len(suite), 20)

        def evaluate_arm(memory_enabled):
            self.api("PUT", "settings/business-memory", {"recipient_id": recipient, "enabled": memory_enabled})
            sid = self.open_global()
            hits = []
            for kind, prompt, should_hit, expected_mid in suite:
                self.provider.calls.clear()
                res = self.global_send(sid, question=prompt)
                if res["status"] == "answered":
                    shown = self.global_show(sid, res)
                    cited_or_retrieved = {c["meeting_id"] for c in shown["citations"]}
                    # For multi-meeting context sent to CaptureModel, count retrieval if the target transcript quote reached the model.
                    target_quote = {
                        m_term: "不计入历史超时累计",
                        m_rule: "双活切换",
                        m_verif: "连续三轮全量压测",
                    }.get(expected_mid)
                    sent_quotes = [u["quote"] for call in self.provider.calls for u in call.get("utterances", ())]
                    matched = (expected_mid in cited_or_retrieved
                               or (bool(target_quote) and any(target_quote in q for q in sent_quotes)))
                    hits.append((kind, should_hit, matched, len(self.provider.calls) > 0))
                else:
                    hits.append((kind, should_hit, False, len(self.provider.calls) > 0))
            return hits

        baseline = evaluate_arm(False)
        with_memory = evaluate_arm(True)

        baseline_hits = sum(1 for _, should_hit, matched, _ in baseline if should_hit and matched)
        memory_hits = sum(1 for _, should_hit, matched, _ in with_memory if should_hit and matched)
        # Significant net recall gain over direct lexical search on paraphrased term/rule/verification queries.
        self.assertGreaterEqual(memory_hits - baseline_hits, 8)
        self.assertEqual(memory_hits, 18)
        # Zero regression on direct hits and zero false-positive dispatches on negative controls.
        for b_item, m_item in zip(baseline, with_memory):
            kind, should_hit, b_ok, _ = b_item
            _, _, m_ok, m_called = m_item
            if should_hit and b_ok:
                self.assertTrue(m_ok)
            if not should_hit:
                self.assertFalse(m_ok)
                self.assertFalse(m_called)

    def test_ask_recall_filters_future_effective_group_per_meeting(self):
        quote_now = "苍山节点常规巡检口令周期为两周。"
        quote_future = "苍山节点常规巡检口令周期为两周，下月正式实施。"
        mid_now, recipient = self._seed_v10_memory_meeting(
            "苍山生效会议", quote_now,
            {
                "kind": "rule", "subject": "苍山节点", "key": "巡检周期",
                "text": "苍山节点常规巡检周期为两周。", "confidence": "explicit", "change": "new",
            },
        )
        mid_future = self.meeting("苍山未来生效会议", days=3, quote=quote_future)
        self.grant(True, mid=mid_future)
        with self.store.transaction() as db:
            # Merge a future-dated group onto the existing entry to simulate cross-meeting merge.
            rows = self.wb.business_memory._project_rows(db, "wb_business_memory_entry", self.owner["project_id"])
            entry = next(row for row in rows if row["key"] == "巡检周期")
            base_group = dict(entry["groups"][0])
            source_key = f"{self.owner['project_id']}:{mid_future}"
            grant_id = "future-grant"
            self.store._put(db, "wb_business_memory_source", source_key, {
                "recipient_id": recipient, "excluded": False, "automatic": False,
                "permission": 1, "grant_id": grant_id,
            })
            meeting_future = self.wb._meeting(db, self.owner, mid_future)
            from live.meeting_archive import final_segments
            future_segs = [s for s in final_segments(self.wb, db, meeting_future) if quote_future in s["text"]]
            future_group = {
                **base_group,
                "meeting_id": mid_future,
                "grant_id": grant_id,
                "effective_on": "2099-01-01",
                "snapshot": self.wb.business_memory._snapshot(db, meeting_future),
                "quotes": [{
                    **base_group["quotes"][0],
                    "meeting_id": mid_future,
                    "segment_id": future_segs[0]["segment_id"],
                    "revision": future_segs[0]["revision"],
                    "event_seq": future_segs[0]["event_seq"],
                    "offset": 0,
                    "length": len(quote_future),
                    "digest": self.wb.business_memory._token(quote_future) if hasattr(self.wb.business_memory, "_token") else base_group["quotes"][0]["digest"],
                }],
            }
            # Ensure digest matches quote_future via _quote helper check.
            from live.business_memory import _token
            future_group["quotes"][0]["digest"] = _token(quote_future)
            entry["groups"].append(future_group)
            self.store._put(db, "wb_business_memory_entry", f"{self.owner['project_id']}:{entry['id']}", entry)

            recalled = self.wb.business_memory.ask_recall(
                db, self.owner["project_id"], recipient, None, lambda _m: True, "苍山节点巡检周期怎么定？"
            )
        self.assertIn(mid_now, recalled["anchors"])
        self.assertNotIn(mid_future, recalled["anchors"])

    def test_ask_recall_matches_v10_short_term_subject(self):
        quote = "我们所说的行业专用模型打包产品对外统称为一模，不单独售卖知识体。"
        mid, recipient = self._seed_v10_memory_meeting(
            "行业模型定义会", quote,
            {
                "kind": "term", "subject": "一模", "key": "定义与边界",
                "text": "一模是一类整合通用模型与行业知识体的专用模型。", "confidence": "explicit", "change": "new",
            },
        )
        with self.store.transaction() as db:
            recalled = self.wb.business_memory.ask_recall(
                db, self.owner["project_id"], recipient, None, lambda _m: True, "一模是什么？"
            )
        self.assertIn(mid, recalled["anchors"])

    def test_global_multi_meeting_sorts_chronologically_and_localizes_source_labels(self):
        self.grant(True, self.old)
        self.grant(True, self.current)
        self.provider.on_call = lambda prompt: {
            "status": "answered",
            "short_answer": "按会议1口径先做旧批核验，会议2补充由周宁牵头。",
            "gap": "会议1与会议2之间的交接节点未明确。",
            "evidence_ids": [1, len(prompt["utterances"])],
        }
        sid = self.open_global()
        result = self.global_send(sid, question="梧桐验收口径怎么定的？")
        shown = self.global_show(sid, result)
        utterances = self.provider.calls[-1]["utterances"]
        self.assertEqual([u["source_label"] for u in utterances[:2]], ["会议1", "会议1"])
        self.assertEqual(utterances[-1]["source_label"], "会议2")
        self.assertTrue(all("meeting_title" not in u and "meeting_date" not in u for u in utterances))
        # Old meeting (days=30) must be 会议1 and current meeting (days=1) must be 会议2.
        self.assertEqual(shown["answer"], "按「梧桐春季评审」口径先做旧批核验，「梧桐秋季评审」补充由周宁牵头。")
        self.assertEqual(shown["uncertainty"], ["「梧桐春季评审」与「梧桐秋季评审」之间的交接节点未明确。"])
        self.assertNotIn("会议1", shown["answer"])
        self.assertNotIn("会议2", shown["answer"])
        self.assertEqual([c["meeting_id"] for c in shown["coverage"]], [self.old, self.current])

    def test_complete_citations_recovers_mid_sentence_continuation_from_sent_utterances(self):
        mid = self.wb.create(self.owner, NewMeeting(title="流式续句会议", data_scope="synthetic"))["id"]
        with self.store.transaction() as db:
            seg1 = {
                "meeting_id": mid, "segment_id": "ep1:mic:s1", "revision": 1,
                "event_seq": 100, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "星桥网关验收口径其实是我们把测试",
                "audio_start_ms": 10000, "audio_end_ms": 15000, "received_at": 100.0,
            }
            seg2 = {
                "meeting_id": mid, "segment_id": "ep1:mic:s2", "revision": 1,
                "event_seq": 164, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "和生产环境分开核验后才算通过。",
                "audio_start_ms": 15000, "audio_end_ms": 20000, "received_at": 105.0,
            }
            self.store._put(db, "wb_segment", f"{mid}:{seg1['segment_id']}", seg1)
            self.store._put(db, "wb_segment", f"{mid}:{seg2['segment_id']}", seg2)
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(created_at=time.time() - 60, state="ended")
            self.wb._save(db, meeting)
        self.grant(True, mid)
        self.provider.on_call = lambda prompt: {
            "status": "answered",
            "short_answer": "星桥网关验收口径是把测试和生产环境分开核验。",
            "evidence_ids": [1],
        }
        sid = self.open_global()
        shown = self.global_show(sid, self.global_send(sid, question="星桥网关验收口径是什么？"))
        self.assertEqual([c["segment_id"] for c in shown["citations"]], ["ep1:mic:s1", "ep1:mic:s2"])

    def test_localized_answer_keeps_the_exact_text_ranges_of_meeting_names(self):
        from live.meeting_ask import _localize_source_labels
        titles = {"会议1": "[项目：一期](https://example.invalid/title)", "会议2": "二期(初稿)"}
        ranges = []
        result = _localize_source_labels("📌会议1与《会议2》均已讨论，会议1仍需核对。", titles, literals=ranges)
        self.assertEqual(result, f"📌「{titles['会议1']}」与《{titles['会议2']}》均已讨论，「{titles['会议1']}」仍需核对。")
        self.assertEqual([result[start:end] for start, end in ranges], [titles["会议1"], titles["会议2"], titles["会议1"]])

    def test_named_meeting_without_selected_evidence_does_not_gain_a_citation(self):
        self.grant(True, self.old)
        self.grant(True, self.current)
        self.provider.on_call = lambda prompt: {
            "status": "answered",
            "short_answer": "会议1按旧批次执行，会议2补充由周宁牵头进行同批复核。",
            "evidence_ids": [2],  # Only cites 会议1, omits 会议2 despite naming it in answer
        }
        sid = self.open_global()
        shown = self.global_show(sid, self.global_send(sid, question="梧桐验收口径怎么定的？"))
        cited_mids = [c["meeting_id"] for c in shown["citations"]]
        self.assertIn(self.old, cited_mids)
        self.assertNotIn(self.current, cited_mids)
        self.assertTrue({self.old, self.current}.issubset({c["meeting_id"] for c in shown["coverage"]}))
        self.assertIn("部分会议没有可核对的引文", shown["uncertainty"][-1])

    @patch("live.meeting_ask_evidence.date", wraps=date)
    def test_global_named_compact_date_meeting_targets_single_meeting_and_passes_metadata(self, calendar):
        calendar.today.return_value = date(2026, 12, 3)
        m1121 = self.meeting("1121会议", days=12, quote="知识体由知识库、图谱、工作流和数据实例共同构成。")
        m1130 = self.meeting("1130 知识体构建", days=3, quote="我们先构建本体，然后用模板把本体弄清楚。")
        with self.store.transaction() as db:
            for mid, ts in ((m1121, datetime(2026, 11, 21, 16, 17).timestamp()),
                            (m1130, datetime(2026, 11, 30, 15, 23).timestamp())):
                m = self.store._get(db, "wb_meeting", mid)
                m["created_at"] = ts
                self.wb._save(db, m)
        self.grant(True, m1121)
        self.grant(True, m1130)
        sid = self.open_global()
        self.provider.calls.clear()
        shown = self.global_show(sid, self.global_send(sid, question="1121 会议的核心要点是什么？"))
        self.assertEqual([c["meeting_id"] for c in shown["coverage"]], [m1121])
        self.assertTrue(all(c["meeting_id"] == m1121 for c in shown["citations"]))
        utterances = self.provider.calls[-1]["utterances"]
        self.assertTrue(all(u.get("meeting_title") == "1121会议" for u in utterances))
        self.assertTrue(all(u.get("meeting_date") == "2026-11-21" for u in utterances))

    @patch("live.meeting_ask_evidence.date", wraps=date)
    def test_single_meeting_overview_includes_v10_memory_anchors_when_summary_absent(self, calendar):
        calendar.today.return_value = date(2026, 12, 3)
        quote = "本次明确了红线指标统一以半开态失败率为准，不计历史累计。"
        mid, _ = self._seed_v10_memory_meeting(
            "1121会议",
            quote,
            {
                "kind": "rule", "subject": "红线指标", "key": "统计口径",
                "text": "红线指标统一以半开态失败率为准，不计历史累计。",
                "confidence": "explicit", "change": "new",
            },
        )
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            m["created_at"] = datetime(2026, 11, 21, 16, 17).timestamp()
            self.wb._save(db, m)
        sid = self.open_global()
        self.provider.calls.clear()
        shown = self.global_show(sid, self.global_send(sid, question="1121 会议的核心要点是什么？"))
        self.assertEqual([c["meeting_id"] for c in shown["coverage"]], [mid])
        sent_quotes = [u["quote"] for u in self.provider.calls[-1]["utterances"]]
        self.assertIn(quote, sent_quotes)

    def test_ask_recall_round_robins_anchors_across_matched_entries(self):
        mid = self.wb.create(self.owner, NewMeeting(title="1201 星澜大模型", data_scope="synthetic"))["id"]
        texts = [
            "评测框架第一部分要核对模型输出质量。",
            "评测框架第二部分要对比海湾研究院模型。",
            "评测框架第三部分要对比顶级通用大模型。",
            "评测框架第四部分要量化得分目标。",
            "CPT 语料可以保留，基模型数据量大时直接进 SFT。",
        ]
        for idx, text in enumerate(texts, 1):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"seg-{idx}", text=text))
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(created_at=time.time() - 86400, state="ended")
            self.wb._save(db, meeting)
        recipient = self.api("GET", "settings/memory/history")["recipient"]["recipient_id"]
        self.api("PUT", "settings/business-memory", {
            "recipient_id": recipient, "enabled": True, "learn_completed": False, "allow_history_questions": True,
        })
        self.wb.business_memory.backfill(self.owner, recipient, [mid])
        self.grant(True, mid=mid)
        work = self.wb.business_memory.claim(self.runtime.principals()[0], recipient)
        self.wb.business_memory.check_work(self.runtime.principals()[0], work, recipient, dispatch=True)
        from live.workbench_runtime import LearningQuote, direct_learning_entries
        ev = {idx: LearningQuote(id=seg["id"], quote=seg["text"], offset=0)
              for idx, seg in enumerate(work["segments"], 1)}
        raw = {"entries": [
            {
                "kind": "verification", "subject": "后训练", "key": "评测框架对照",
                "text": "后训练用评测框架核验并对比外部模型。", "aliases": [],
                "confidence": "explicit", "change": "new", "evidence_ids": [1, 2, 3, 4],
            },
            {
                "kind": "rule", "subject": "CPT 预训练", "key": "直接进 SFT 条件",
                "text": "CPT 语料保留，基模型数据量大时直接进 SFT。", "aliases": [],
                "confidence": "explicit", "change": "new", "evidence_ids": [5],
            },
        ]}
        parsed = direct_learning_entries(raw, ev)
        self.assertTrue(self.wb.business_memory.finish(self.runtime.principals()[0], work, recipient, reviewed=parsed))
        with self.store.transaction() as db:
            recalled = self.wb.business_memory.ask_recall(
                db, self.owner["project_id"], recipient, "", lambda _: True,
                "星澜大模型后训练评测与 CPT SFT 怎么定？",
            )
        anchor_ids = [ref["segment_id"] for ref in recalled["anchors"][mid]]
        self.assertEqual(len(anchor_ids), 4)
        self.assertTrue(any(sid.endswith("seg-1") for sid in anchor_ids))
        self.assertTrue(any(sid.endswith("seg-5") for sid in anchor_ids))

    def test_corrected_memory_entry_injects_preferred_terms_without_leaking_prose(self):
        raw_quote = "所以林千的那个评测框架非常重要，能定量看后训练效果。"
        mid, recipient = self._seed_v10_memory_meeting(
            "1201 星澜大模型",
            raw_quote,
            {
                "kind": "term", "subject": "评测框架", "key": "组成与用途",
                "text": "林千评测框架是定量评估后训练效果的体系。",
                "aliases": [], "confidence": "explicit", "change": "new",
            },
        )
        entries = self.api("GET", "settings/business-memory")["entries"]
        entry = next(item for item in entries if item["subject"] == "评测框架")
        self.wb.business_memory.edit(self.owner, {
            "kind": entry["kind"], "subject": entry["subject"], "key": entry["key"],
            "text": "林骞评测框架是定量评估后训练效果的体系，内部备注勿泄露。",
            "aliases": entry["aliases"], "effective_on": entry["effective_on"], "scope": entry["scope"],
            "pinned": False,
        }, entry_id=entry["id"])
        sid = self.open_global()
        self.provider.calls.clear()
        shown = self.global_show(sid, self.global_send(sid, question="星澜大模型评测框架怎么用的？"))
        self.assertEqual(shown["status"], "answered")
        prompt = self.provider.calls[-1]
        self.assertIn({"kind": "term", "mentioned_as": "林千", "preferred_as": "林骞"},
                      prompt.get("preferred_terms", []))
        self.assertNotIn("内部备注勿泄露", json.dumps(prompt, ensure_ascii=False))

    def test_single_meeting_colloquial_overview_triggers_overview_selection(self):
        from live.meeting_ask_evidence import _is_single_meeting_overview
        self.assertTrue(_is_single_meeting_overview("这个会议主要说了什么", "季度评审会", "", ()))
        self.assertTrue(_is_single_meeting_overview("这个会议说什么", "季度评审会", "", ()))
        self.assertTrue(_is_single_meeting_overview("这场会讲什么", "季度评审会", "", ()))
        self.assertTrue(_is_single_meeting_overview("这场会主要聊了啥", "季度评审会", "", ()))
        self.assertTrue(_is_single_meeting_overview("这个会议主要谈了哪些议题", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("这个会议关于梧桐说了什么", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("谁说了算", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("谁说了？", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("他主要说了什么？", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("那版主要定了什么", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("这批主要说了什么", "季度评审会", "", ()))
        self.assertFalse(_is_single_meeting_overview("那曲主要说了什么", "季度评审会", "", ()))

        mid = self.wb.create(self.owner, NewMeeting(title="季度评审会", data_scope="synthetic"))["id"]
        key_text = "本次评审确定新平台采用模块化路线，并优先落地检索与协作场景。"
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-key", text=key_text))
        for idx in range(1, 16):
            self.wb.utterance(
                self.owner,
                mid,
                Utterance(segment_id=f"seg-noise-{idx}", text=f"这个主要说说第{idx}个测试超时片段。"),
            )
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(
                created_at=time.time() - 3600,
                state="ended",
                summary={
                    "state": "completed",
                    "result": {
                        "overview": "本次评审明确通专融合路线。",
                        "topics": [{
                            "text": "确定通专融合路线与首批落地场景",
                            "source_refs": [{"segment_id": f"manual:{self.owner['id']}:seg-key", "revision": 1, "quote": key_text[:40]}],
                        }],
                        "decisions": [],
                        "actions": [],
                        "open_questions": [],
                    },
                },
            )
            self.wb._save(db, meeting)
        self.grant(True, mid)
        sid = self.open_workspace_from_meeting(mid)
        self.provider.calls.clear()
        shown = self.global_show(sid, self.global_send(sid, question="这个会议主要说了什么", scope_meeting_id=mid))
        self.assertEqual(shown["status"], "answered")
        sent_quotes = [u["quote"] for u in self.provider.calls[-1]["utterances"]]
        self.assertIn(key_text, sent_quotes)

    def test_meeting_reply_validation_normalization_retry_and_error_message(self):
        self.grant(True, self.current)
        sid = self.open_global()

        # 1) Duplicate evidence_ids and >360-char overview short_answer succeed on first call
        long_answer = "本次会议确认：" + "梧桐验收口径选同批复核由周宁牵头。" * 25
        self.assertGreater(len(long_answer), 400)
        self.provider.calls.clear()
        self.provider.on_call = lambda prompt: {
            "status": "answered",
            "short_answer": long_answer,
            "gap": "",
            "evidence_ids": [1, 1, len(prompt["utterances"]), len(prompt["utterances"])],
        }
        shown = self.global_show(sid, self.global_send(sid, question="梧桐验收口径怎么定的？", scope_meeting_id=self.current))
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(shown["answer"], long_answer)

        # 2) Missing gap on partial status gives explicit validation_feedback and recovers on retry
        self.provider.calls.clear()
        attempt_counter = {"n": 0}

        def partial_then_fixed(prompt):
            attempt_counter["n"] += 1
            if attempt_counter["n"] == 1:
                return {
                    "status": "partial",
                    "short_answer": self.new_quote,
                    "gap": "",
                    "evidence_ids": [len(prompt["utterances"])],
                    "extra_note": "should be stripped on retry",
                }
            return {
                "status": "partial",
                "short_answer": self.new_quote,
                "gap": "具体执行截止日期尚未在会议中明确。",
                "evidence_ids": [len(prompt["utterances"])],
            }

        self.provider.on_call = partial_then_fixed
        shown_retry = self.global_show(sid, self.global_send(sid, question="梧桐验收安排？", scope_meeting_id=self.current))
        self.assertEqual(len(self.provider.calls), 2)
        retry_prompt = self.provider.calls[1]
        self.assertEqual(retry_prompt["validation_feedback"], [{"field": "gap", "code": "missing_gap"}])
        self.assertIn("evidence_ids", retry_prompt["correction_instruction"])
        self.assertEqual(shown_retry["uncertainty"], ["具体执行截止日期尚未在会议中明确。"])

        # 3) Terminal OutputValidationError reports validation cause rather than quota/connection error
        self.provider.calls.clear()
        self.provider.on_call = lambda _prompt: {
            "status": "answered",
            "short_answer": self.new_quote,
            "gap": "",
            "evidence_ids": [999],
        }
        failed = self.global_send(sid, question="梧桐复核人是谁？", scope_meeting_id=self.current, status=502)
        self.assertIn("未通过校验", failed["error"])
        self.assertNotIn("检查模型连接和额度", failed["error"])
        self.assertNotIn("。 ", failed["error"])

        # 4) Contract isolation & no silent truncation of overflow/invalid IDs
        from pydantic import ValidationError
        from live.output_validation import issues_for
        from live.workbench_contracts import AskMeetingReply, MeetingReply
        from live.workbench_runtime import _normalize_meeting_reply

        with self.assertRaises(ValidationError) as strict_err:
            MeetingReply.model_validate({
                "status": "answered",
                "short_answer": "简短回答",
                "gap": "缺" * 181,
                "evidence_ids": [1, 2, 3, 4, 5],
            })
        strict_fields = {item["field"] for item in issues_for(strict_err.exception)}
        self.assertEqual(strict_fields, {"gap", "evidence_ids"})

        with self.assertRaises(ValidationError) as missing_ev_err:
            AskMeetingReply.model_validate({
                "status": "answered",
                "short_answer": "无依据回答",
                "gap": "",
                "evidence_ids": [],
            })
        self.assertEqual(issues_for(missing_ev_err.exception), [{"field": "evidence_ids", "code": "missing_evidence_ids"}])

        normalized = _normalize_meeting_reply(
            {"status": "answered", "short_answer": "ok", "evidence_ids": [1, 1, 2, 3, 4, 5, 6, 7, 8, 999]},
            AskMeetingReply,
        )
        self.assertEqual(normalized["evidence_ids"], [1, 2, 3, 4, 5, 6, 7, 8, 999])


if __name__ == "__main__":
    unittest.main()
