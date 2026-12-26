"""V4 W04 acceptance tests (T04.1-T04.6): finished business memory reuse and emergency opt-out.

All fixtures are 100% synthetic (F08) and isolated in temporary directories with loopback HTTP
receivers A, B, and temporary C. No real workspace, real credentials, or external network is touched.
"""

from datetime import date
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from live.business_memory import (
    BusinessMemory,
    FINISHED_MEMORY_ASK_DISABLE_ENV,
    validate_finished_memory_ask_env,
)
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance
from tests import test_business_memory_lifecycle as legacy
from tests import test_memory_learning_quality_runtime as quality
from tests import test_workbench_ask_session as ask


ROOT = Path(__file__).resolve().parents[1]

# F08 synthetic markers: each plane carries an independent marker to detect cross-plane leakage.
F08_RULE_1 = "青岚样机交付核验须附双人复核单（F08-CARD-ALPHA）。"
F08_RULE_2 = "青岚样机交付核验须保留封样编号（F08-CARD-BETA）。"
F08_RULE_3 = "青岚样机交付核验须同步归档检验纪要（F08-CARD-GAMMA）。"
F08_RULE_4 = "青岚样机交付核验须登记批次校验码（F08-CARD-DELTA）。"
F08_RAW_MARKER = "会场旁注原话：负责人林川在12月10日评审会上口头补充F08-RAW-ONLY-SEAL。"
F08_ATTACHMENT_MARKER = "F08-LOCAL-ATTACHMENT-SEAL-9921"
F08_OTHER_TOPIC_RULE = "白榆演练定在25日并由运维组值守（F08-OTHER-TOPIC-BAIYU）。"
F08_QUESTION = "青岚样机交付核验有什么规定？"


class W04FinishedMemoryReuseTests(unittest.TestCase):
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

    def start_loopback_receiver(self, name, on_call=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ask.CaptureModel)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.calls, server.payloads = [], []
        server.on_call = on_call or (lambda prompt: {"card_ids": [1]})
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return server, name

    def switch_to_receiver(self, server, name):
        settings = self.wb.provider_settings
        with settings.lock:
            candidate = settings.current.model_copy(
                update={
                    "revision": settings.current.revision + 1,
                    "model": settings.current.model.model_copy(
                        update={
                            "name": name,
                            "base_url": f"http://127.0.0.1:{server.server_port}",
                        }
                    ),
                }
            )
            services = self.runtime.prepare_configuration(candidate)
            settings.commit(candidate)
            self.runtime.install_configuration(services, candidate.capabilities())
            self.wb.meeting_ask.sync_recipient()
        return self.wb.meeting_ask.current_recipient()["recipient_id"]

    def consent_artifacts(self, rid):
        return self.api(
            "PUT",
            "settings/business-memory",
            {"recipient_id": rid, "enabled": True, "artifact_contract": 1},
        )

    def ask_global(self, sid, question=F08_QUESTION, status=200):
        return self.api("POST", "ask", {"session_id": sid, "question": question}, status)

    def display_turn(self, sid, reply, status=200):
        return self.api(
            "POST",
            "ask",
            {"session_id": sid, "turn_id": reply["turn_id"], "display": True},
            status,
        )

    def seed_f08_in_a(self):
        rules = [
            (F08_RULE_1, "青岚样机", "交付核验"),
            (F08_RULE_2, "青岚样机", "封样规定"),
            (F08_RULE_3, "青岚样机", "纪要归档"),
            (F08_RULE_4, "青岚样机", "批次校验"),
            (F08_OTHER_TOPIC_RULE, "白榆演练", "演练排期"),
        ]

        def reply(prompt):
            found = []
            for text, subject, key in rules:
                ref = quality.evidence_id(prompt, text)
                if ref:
                    found.append(quality.draft(text, [ref], key=key, subject=subject))
            return {"entries": found}

        self.model_reply = reply
        m1 = self.meeting([F08_RAW_MARKER, F08_RULE_1, F08_RULE_2])
        m2 = self.meeting([F08_RULE_1, F08_RULE_3, F08_RULE_4])
        m3 = self.meeting([F08_OTHER_TOPIC_RULE])

        # Inject a synthetic local attachment passage marker in SQLite to prove it never leaks.
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                (m1, "doc-f08", "chunk-1", 1, "附件页", F08_ATTACHMENT_MARKER),
            )
            meeting = self.store._get(db, "wb_meeting", m1)
            meeting["title"] = "青岚十二月样机评审"
            self.wb._save(db, meeting)

        self.drain()
        with self.store.read_transaction() as db:
            jobs = list(
                db.execute("SELECT id,data FROM records WHERE kind='wb_business_memory_job' ORDER BY id")
            )
        entries = self.memory.settings(self.owner, self.recipient)["entries"]
        ready_texts = {e["text"] for e in entries if e["status"] == "ready"}
        for expected in (F08_RULE_1, F08_RULE_2, F08_RULE_3, F08_RULE_4, F08_OTHER_TOPIC_RULE):
            self.assertIn(expected, ready_texts)
        return [m1, m2, m3], entries, jobs

    def test_t04_1_f08_switch_unconfirmed_zero_cards_then_confirmed_max_three_strict_wire_bounds(self):
        """T04.1: F08 learned in A -> switch to B unconfirmed (0 cards) -> confirm B (<=3 cards, <=400/120 limits, 0 leaks/jobs)."""
        mids, entries, initial_jobs = self.seed_f08_in_a()
        a_learning_calls = len(self.model.calls)

        # Also add two boundary-exceeding manual/edited rules (>400 chars rule, >120 chars scope)
        # and two exact-boundary rules (==400 chars, ==120 chars) in a separate check.
        over_rule = "青岚样机交付核验补充：" + ("甲" * 395)  # > 400 chars
        over_scope = "青岚样机交付核验条件" + ("乙" * 115)  # > 120 chars
        self.assertGreater(len(over_rule), 400)
        self.assertGreater(len(over_scope), 120)
        over_entry_1 = self.memory.edit(
            self.owner,
            {
                "kind": "rule",
                "subject": "青岚样机",
                "key": "超长规则",
                "scope": "",
                "text": "青岚样机交付核验补充占位规则。",
                "aliases": [],
                "effective_on": "2026-12-01",
                "pinned": True,
            },
        )
        over_entry_2 = self.memory.edit(
            self.owner,
            {
                "kind": "rule",
                "subject": "青岚样机",
                "key": "超长条件",
                "scope": "常规批次",
                "text": "青岚样机交付核验须检查超长范围标记（F08-OVER-SCOPE）。",
                "aliases": [],
                "effective_on": "2026-12-01",
                "pinned": True,
            },
        )
        # Inject oversized stored rule (>400) and scope (>120) rows in SQLite to verify artifact_selection excludes them.
        with self.store.transaction() as db:
            pid = self.owner["project_id"]
            r1 = self.store._get(db, "wb_business_memory_entry", f"{pid}:{over_entry_1['id']}")
            r1["text"] = over_rule
            self.store._put(db, "wb_business_memory_entry", f"{pid}:{over_entry_1['id']}", r1)
            r2 = self.store._get(db, "wb_business_memory_entry", f"{pid}:{over_entry_2['id']}")
            r2["scope"] = over_scope
            self.store._put(db, "wb_business_memory_entry", f"{pid}:{over_entry_2['id']}", r2)

        receiver_b, name_b = self.start_loopback_receiver(
            "synthetic-receiver-b",
            on_call=lambda prompt: {"card_ids": [1, 2]},
        )
        rid_b = self.switch_to_receiver(receiver_b, name_b)
        self.assertNotEqual(rid_b, self.recipient)

        # Unconfirmed B: viewing settings, legacy enable without artifact_contract=1, and asking send 0 cards to B.
        view_before = self.api("GET", "settings/business-memory")
        self.assertFalse(view_before["artifact_authorized"])
        self.api("PUT", "settings/business-memory", {"recipient_id": rid_b, "enabled": True})
        sid_unconfirmed = self.api("POST", "ask/session", {}, 201)["session_id"]
        unconfirmed_reply = self.ask_global(sid_unconfirmed)
        self.assertNotEqual(unconfirmed_reply["status"], "answered")
        self.assertEqual(len(receiver_b.calls), 0)

        # Confirm B for finished artifacts: confirmation itself makes 0 model calls.
        confirmed_view = self.consent_artifacts(rid_b)
        self.assertTrue(confirmed_view["artifact_authorized"])
        self.assertEqual(len(receiver_b.calls), 0)

        sid = self.api("POST", "ask/session", {}, 201)["session_id"]
        shown = self.display_turn(sid, self.ask_global(sid))
        self.assertEqual(shown["status"], "answered")
        self.assertEqual(shown["citations"], [])
        self.assertTrue(shown["memory_basis"])
        self.assertEqual(len(receiver_b.calls), 1)
        self.assertEqual(len(self.model.calls), a_learning_calls)

        prompt = receiver_b.calls[0]
        self.assertEqual(set(prompt.keys()), {"question", "cards"})
        self.assertEqual(prompt["question"], F08_QUESTION)
        # 4 eligible matching F08 cards exist; at most 3 may be sent, and >400 / >120 cards are excluded.
        self.assertEqual(len(prompt["cards"]), 3)
        self.assertEqual([c["id"] for c in prompt["cards"]], [1, 2, 3])
        for card in prompt["cards"]:
            self.assertEqual(set(card.keys()), {"id", "rule", "scope", "effective_on"})
            self.assertLessEqual(len(card["rule"]), 400)
            self.assertLessEqual(len(card["scope"]), 120)

        wire = json.dumps(receiver_b.payloads, ensure_ascii=False)
        card_ids = [e["id"] for e in entries]
        for forbidden in (
            F08_RAW_MARKER,
            "F08-RAW-ONLY-SEAL",
            F08_ATTACHMENT_MARKER,
            F08_OTHER_TOPIC_RULE,
            "F08-OTHER-TOPIC-BAIYU",
            "F08-OVER-SCOPE",
            over_rule,
            *mids,
            *card_ids,
            "utterances",
            "previous_turns",
        ):
            self.assertNotIn(forbidden, wire)

        with self.store.read_transaction() as db:
            after_jobs = list(
                db.execute("SELECT id,data FROM records WHERE kind='wb_business_memory_job' ORDER BY id")
            )
            self.assertEqual(initial_jobs, after_jobs)
            cfg = self.memory._config(db, self.owner["project_id"])
            self.assertFalse(cfg["learn_future"] or cfg["learn_completed"] or cfg["realtime"] or cfg["history"])

    def test_t04_2_provenance_time_and_person_followups_across_four_raw_permission_combinations(self):
        """T04.2: Provenance/time/person questions never use finished cards; test all 4 raw permission combos + per-meeting exclusion."""
        mids, _, _ = self.seed_f08_in_a()
        target_mid = mids[0]
        receiver_b, name_b = self.start_loopback_receiver(
            "synthetic-receiver-b",
            on_call=lambda prompt: (
                {"card_ids": [1]} if "cards" in prompt else ask.CaptureModel.reply(prompt)
            ),
        )
        rid_b = self.switch_to_receiver(receiver_b, name_b)
        self.consent_artifacts(rid_b)

        attribution_questions = [
            "回看青岚十二月样机评审，青岚样机交付核验是怎么定的？",
            f"{date.today().isoformat()}那场会上青岚样机交付核验在什么时间讨论的？",
            "哪次会议谁负责提出青岚样机交付核验复核单？",
        ]

        # Orthogonal matrix: allow_history_questions (raw transcript Ask default) x memory.history (recall anchors)
        combinations = [
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ]
        for allow_raw_history, allow_memory_recall in combinations:
            with self.subTest(
                allow_history_questions=allow_raw_history,
                memory_history=allow_memory_recall,
            ):
                receiver_b.calls.clear()
                self.api(
                    "PUT",
                    "settings/business-memory",
                    {
                        "recipient_id": rid_b,
                        "enabled": True,
                        "artifact_contract": 1,
                        "allow_history_questions": allow_raw_history,
                        "realtime": allow_memory_recall,
                        "history": allow_memory_recall,
                    },
                )
                for q in attribution_questions:
                    sid = self.api("POST", "ask/session", {}, 201)["session_id"]
                    res = self.ask_global(sid, q)
                    # Finished cards must NEVER answer historical attribution in any combination.
                    for call in receiver_b.calls:
                        self.assertNotIn("cards", call)
                    if not allow_raw_history:
                        self.assertIn(res["status"], {"approve", "choose", "local"})
                        self.assertEqual(len(receiver_b.calls), 0)
                    else:
                        if res["status"] == "choose":
                            chosen = next(
                                (c["meeting_id"] for c in res["candidates"] if c["meeting_id"] == target_mid),
                                res["candidates"][0]["meeting_id"],
                            )
                            res = self.api(
                                "POST",
                                "ask",
                                {"session_id": sid, "turn_id": res["turn_id"], "meeting_id": chosen},
                            )
                        self.assertEqual(res["status"], "answered")
                        shown = self.display_turn(sid, res)
                        self.assertNotIn("memory_basis", shown)
                        self.assertTrue(shown["citations"])
                        self.assertIn("utterances", receiver_b.calls[-1])

                # Per-meeting exclusion MUST always block that meeting even when default allow_raw_history=True.
                self.api(
                    "PUT",
                    f"settings/memory/history/{target_mid}",
                    {"recipient_id": rid_b, "allowed": False, "excluded": True},
                )
                receiver_b.calls.clear()
                sid_excl = self.api("POST", "ask/session", {}, 201)["session_id"]
                excl_res = self.ask_global(sid_excl, attribution_questions[0])
                self.assertIn(excl_res["status"], {"approve", "choose", "local"})
                for wire_call in receiver_b.calls:
                    self.assertNotIn("F08-RAW-ONLY-SEAL", json.dumps(wire_call, ensure_ascii=False))
                # Clear per-meeting override back to default for the next matrix iteration.
                with self.store.transaction() as db:
                    db.execute(
                        "DELETE FROM records WHERE kind='wb_history_grant' AND id LIKE ?",
                        (f"%:{target_mid}",),
                    )

    def test_t04_3_temporary_receiver_roundtrip_search_change_and_disable_reenable(self):
        """T04.3: Temp receiver C -> restore, A->B->A, search-only change, and disable->re-enable never revive stale grants or relearn."""
        mids, _, initial_jobs = self.seed_f08_in_a()
        rid_a = self.recipient
        self.consent_artifacts(rid_a)
        # Grant A an independent per-meeting raw history permission to verify B/C roundtrips do not clobber it.
        self.api(
            "PUT",
            f"settings/memory/history/{mids[0]}",
            {"recipient_id": rid_a, "allowed": True},
        )

        receiver_b, name_b = self.start_loopback_receiver("synthetic-receiver-b")
        receiver_c, name_c = self.start_loopback_receiver("synthetic-receiver-c")

        # A -> B (confirmed) -> temporary C (confirmed) -> back to B -> back to A
        rid_b = self.switch_to_receiver(receiver_b, name_b)
        self.consent_artifacts(rid_b)
        with self.store.read_transaction() as db:
            self.assertIsNotNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_b, F08_QUESTION))

        rid_c = self.switch_to_receiver(receiver_c, name_c)
        self.assertNotIn(rid_c, {rid_a, rid_b})
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_c, F08_QUESTION))
        self.consent_artifacts(rid_c)
        sid_c = self.api("POST", "ask/session", {}, 201)["session_id"]
        self.display_turn(sid_c, self.ask_global(sid_c))
        self.assertEqual(len(receiver_c.calls), 1)
        self.assertEqual(len(receiver_b.calls), 0)

        # Restore back to B without re-confirming artifact_contract=1: B->C->B mints a fresh approval epoch
        # and prior B/C artifact grants must NOT auto-revive.
        rid_b_again = self.switch_to_receiver(receiver_b, name_b)
        self.assertNotEqual(rid_b_again, rid_b)
        self.api("PUT", "settings/business-memory", {"recipient_id": rid_b_again, "enabled": True})
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_b_again, F08_QUESTION))

        # Switch back to A (A->B->C->B->A): mints fresh approval epoch requiring explicit artifact_contract=1 again,
        # with zero relearning jobs created.
        settings = self.wb.provider_settings
        with settings.lock:
            candidate = settings.current.model_copy(
                update={
                    "revision": settings.current.revision + 1,
                    "model": settings.current.model.model_copy(
                        update={
                            "name": "fixture-model",
                            "base_url": f"http://127.0.0.1:{self.model.server_port}",
                        }
                    ),
                }
            )
            services = self.runtime.prepare_configuration(candidate)
            settings.commit(candidate)
            self.runtime.install_configuration(services, candidate.capabilities())
            self.wb.meeting_ask.sync_recipient()
        rid_a_return = self.wb.meeting_ask.current_recipient()["recipient_id"]
        self.assertNotEqual(rid_a_return, rid_a)
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_a_return, F08_QUESTION))
        self.consent_artifacts(rid_a_return)
        self.api(
            "PUT",
            f"settings/memory/history/{mids[0]}",
            {"recipient_id": rid_a_return, "allowed": True},
        )
        with self.store.read_transaction() as db:
            self.assertIsNotNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_a_return, F08_QUESTION))

        # Search-only settings change (global search provider + per-meeting search toggle) retains all valid cards
        # AND does NOT revoke existing independent raw history or artifact grants on rid_a_return.
        self.wb.capabilities["search_enabled"] = True
        with settings.lock:
            search_changed = settings.current.model_copy(
                update={
                    "revision": settings.current.revision + 1,
                    "search": settings.current.search.model_copy(
                        update={"provider": "tavily", "base_url": "https://api.tavily.com", "enabled": False, "use_model_key": False}
                    ),
                }
            )
            services = self.runtime.prepare_configuration(search_changed)
            settings.commit(search_changed)
            self.runtime.install_configuration(services, search_changed.capabilities())
            self.wb.meeting_ask.sync_recipient()
        self.wb.capabilities["search_enabled"] = True
        self.assertEqual(self.wb.meeting_ask.current_recipient()["recipient_id"], rid_a_return)
        self.wb.permissions(self.owner, mids[0], MeetingPermissions(model=True, search=True))
        history_after_search = self.api("GET", "settings/memory/history")
        m0_row = next(m for m in history_after_search["meetings"] if m["meeting_id"] == mids[0])
        self.assertTrue(m0_row["allowed"])
        with self.store.read_transaction() as db:
            sel = self.memory.artifact_selection(db, self.owner["project_id"], rid_a_return, F08_QUESTION)
            self.assertIsNotNone(sel)
            self.assertEqual(len(sel["cards"]), 3)
            after_jobs = list(
                db.execute("SELECT id,data FROM records WHERE kind='wb_business_memory_job' ORDER BY id")
            )
            self.assertEqual(initial_jobs, after_jobs)

        # Disable business memory then re-enable without artifact_contract=1: does NOT revive artifact grant.
        self.api("PUT", "settings/business-memory", {"recipient_id": rid_a_return, "enabled": False})
        self.api("PUT", "settings/business-memory", {"recipient_id": rid_a_return, "enabled": True})
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.owner["project_id"], rid_a_return, F08_QUESTION))

    def test_t04_4_revocation_before_handoff_after_reply_before_reopen_and_no_raw_fallback(self):
        """T04.4: Revoke before handoff (0 wire calls), after reply / in-flight, before reopening old session, and no raw fallback on failure."""
        mids, _, _ = self.seed_f08_in_a()
        receiver_b, name_b = self.start_loopback_receiver("synthetic-receiver-b")
        rid_b = self.switch_to_receiver(receiver_b, name_b)
        self.consent_artifacts(rid_b)
        sid = self.api("POST", "ask/session", {}, 201)["session_id"]

        # 1) Revoke immediately before handoff (before_dispatch hook): 0 wire requests reach B.
        original_ask = self.runtime.model.ask_from_artifacts

        def revoke_at_handoff(content, **hooks):
            self.memory.configure(self.owner, rid_b, False)
            return original_ask(content, **hooks)

        with patch.object(self.runtime.model, "ask_from_artifacts", side_effect=revoke_at_handoff):
            self.ask_global(sid, status=409)
        self.assertEqual(len(receiver_b.calls), 0)

        # 2) Revoke while in-flight / after response received before display: late reply rejected, 0 saved turns.
        self.consent_artifacts(rid_b)

        def revoke_while_in_flight(_prompt):
            self.memory.configure(self.owner, rid_b, False)
            return {"card_ids": [1]}

        receiver_b.on_call = revoke_while_in_flight
        self.ask_global(sid, status=409)
        self.assertEqual(len(receiver_b.calls), 1)
        self.assertEqual(self.api("GET", f"ask/session/{sid}")["turns"], [])

        # 3) Normal answer displayed, then source excluded / authorization revoked before reopening old session:
        #    old answer & stale references are no longer displayed.
        receiver_b.on_call = lambda _prompt: {"card_ids": [1]}
        self.consent_artifacts(rid_b)
        shown = self.display_turn(sid, self.ask_global(sid))
        self.assertIn(F08_RULE_1[:10], shown["answer"])
        self.assertTrue(self.api("GET", f"ask/session/{sid}")["turns"][0]["answer"])

        self.memory.exclude(self.owner, mids[0], True)
        self.memory.exclude(self.owner, mids[1], True)
        reopened = self.api("GET", f"ask/session/{sid}")["turns"][0]
        self.assertIn("已变更", reopened["answer"])
        self.assertNotIn(F08_RULE_1, reopened["answer"])
        for marker in ("F08-CARD-ALPHA", "F08-CARD-BETA", "F08-CARD-GAMMA", "F08-CARD-DELTA"):
            self.assertNotIn(marker, json.dumps(reopened, ensure_ascii=False))

        # 4) After dispatch, model error / invalid card_ids / timeout NEVER falls back to sending raw utterances,
        #    even if raw history permission WAS enabled!
        self.memory.edit(
            self.owner,
            {
                "kind": "rule",
                "subject": "青岚样机",
                "key": "独立兜底核验",
                "scope": "",
                "text": "青岚样机交付核验须保留独立校验单（F08-MANUAL-GUARD）。",
                "aliases": [],
                "effective_on": "2026-12-01",
                "pinned": True,
            },
        )
        self.api(
            "PUT",
            "settings/business-memory",
            {"recipient_id": rid_b, "enabled": True, "artifact_contract": 1, "allow_history_questions": True},
        )
        receiver_b.calls.clear()
        receiver_b.on_call = lambda _prompt: {"card_ids": [99]}  # Invalid out-of-range card_id (1 bounded correction retry, 0 raw fallback)
        sid_err = self.api("POST", "ask/session", {}, 201)["session_id"]
        self.ask_global(sid_err, status=502)
        self.assertEqual(len(receiver_b.calls), 2)
        self.assertEqual(set(receiver_b.calls[0].keys()), {"cards", "question"})
        self.assertEqual(
            set(receiver_b.calls[1].keys()),
            {"cards", "question", "correction_instruction", "validation_feedback"},
        )
        for call_payload in receiver_b.calls:
            self.assertNotIn("utterances", call_payload)

        # Transport OutcomeUnknown after dispatch: 1 wire attempt, 0 retries, 0 raw fallback!
        receiver_b.calls.clear()
        with patch("requests.Session.send", side_effect=ask.requests.ReadTimeout("synthetic lid-close") if hasattr(ask, "requests") else __import__("requests").ReadTimeout("synthetic lid-close")):
            self.ask_global(sid_err, status=502)
        self.assertEqual(len(receiver_b.calls), 0)

    def test_t04_5_family_conflict_partial_source_legacy_writer_and_channel_disable(self):
        """T04.5: Same-family conflict, partial remaining source, legacy writer / upgrade-rollback-upgrade, and channel opt-out."""
        # Use isolated lineage harness for crisp deterministic conflict / partial-source / legacy-writer verification.
        lineage = legacy.BusinessMemoryTest()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)

        def select_for(rid="receiver-b"):
            with lineage.store.read_transaction() as db:
                return lineage.memory.artifact_selection(db, lineage.project, rid, "北区项目验收怎么做？")

        # 1) Same-family conflict: two credible rules in same family suppress finished-card answer.
        lineage.meeting("m_stable", "2026-08-01", legacy.OLD_RULE)
        lineage.learn("m_stable", lineage.entry())
        lineage.memory.configure(lineage.owner, "receiver-b", True, artifact_contract=1)
        self.assertEqual([c["text"] for c in select_for()["cards"]], [legacy.OLD_RULE])

        lineage.memory.configure(lineage.owner, legacy.RECIPIENT, True)
        lineage.meeting("m_conflict", "2026-08-03", "接下来：" + legacy.NEW_RULE)
        lineage.learn("m_conflict", lineage.entry(text=legacy.NEW_RULE, quote="接下来：" + legacy.NEW_RULE))
        lineage.memory.configure(lineage.owner, "receiver-b", True, artifact_contract=1)
        self.assertIsNone(select_for())

        # Excluding the conflicting source restores the single supported rule; re-opening exclusion does NOT auto-revive.
        lineage.memory.exclude(lineage.owner, "m_conflict", True)
        self.assertEqual([c["text"] for c in select_for()["cards"]], [legacy.OLD_RULE])

        # 2) Partial remaining source: excluding complete source freezes composite rule to unavailable.
        lineage2 = legacy.BusinessMemoryTest()
        lineage2.setUp()
        self.addCleanup(lineage2.doCleanups)
        composite = "北区项目验收只计有效样本数，夜班须附复核单"
        half_only = "北区项目验收只计有效样本数"
        lineage2.meeting("m_full", "2026-08-01", composite)
        lineage2.meeting("m_half", "2026-08-02", half_only)
        lineage2.learn("m_full", lineage2.entry(text=composite))
        lineage2.learn("m_half", lineage2.entry(text=composite, quote=half_only))
        lineage2.memory.configure(lineage2.owner, "receiver-b", True, artifact_contract=1)
        with lineage2.store.read_transaction() as db:
            self.assertIsNotNone(
                lineage2.memory.artifact_selection(db, lineage2.project, "receiver-b", "北区项目验收怎么做？")
            )
        lineage2.memory.exclude(lineage2.owner, "m_full", True)
        with lineage2.store.read_transaction() as db:
            self.assertIsNone(
                lineage2.memory.artifact_selection(db, lineage2.project, "receiver-b", "北区项目验收怎么做？")
            )
        only_entry = lineage2.memory.settings(lineage2.owner, "receiver-b")["entries"][0]
        self.assertEqual(only_entry["status"], "unavailable")

        # 3) Legacy writer write + upgrade-rollback-upgrade without receipt cannot revive grant.
        with lineage.store.transaction() as db:
            cfg = lineage.memory._config(db, lineage.project)
            lineage.store._put(db, "wb_business_memory_settings", lineage.project, {**cfg, "enabled": False})
            cfg = lineage.memory._config(db, lineage.project)
            lineage.store._put(db, "wb_business_memory_settings", lineage.project, {**cfg, "enabled": True})
        self.assertIsNone(select_for())
        lineage.memory.configure(lineage.owner, "receiver-b", True, artifact_contract=1)
        self.assertIsNotNone(select_for())
        with lineage.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind IN ('wb_memory_artifact_source','wb_business_memory_source')")
            db.execute("DELETE FROM records WHERE kind='wb_schema' AND id='finished_memory_source_receipts_v1'")
        reupgraded = BusinessMemory(lineage.memory.wb)
        with lineage.store.read_transaction() as db:
            self.assertIsNone(reupgraded.artifact_selection(db, lineage.project, "receiver-b", "北区项目验收怎么做？"))

        # 4) Closing finished-memory channel (VERA_DISABLE_FINISHED_MEMORY_ASK=1) keeps cards intact and preserves legacy raw Ask path.
        mids, _, _ = self.seed_f08_in_a()
        receiver_b, name_b = self.start_loopback_receiver(
            "synthetic-receiver-b",
            on_call=lambda prompt: (
                {"card_ids": [1]} if "cards" in prompt else ask.CaptureModel.reply(prompt)
            ),
        )
        rid_b = self.switch_to_receiver(receiver_b, name_b)
        self.consent_artifacts(rid_b)
        self.api("PUT", f"settings/memory/history/{mids[0]}", {"recipient_id": rid_b, "allowed": True})
        with patch.dict("os.environ", {FINISHED_MEMORY_ASK_DISABLE_ENV: "1"}):
            settings_disabled = self.api("GET", "settings/business-memory")
            self.assertFalse(settings_disabled["artifact_ask_available"])
            self.assertGreaterEqual(len(settings_disabled["entries"]), 5)
            sid_legacy = self.api("POST", "ask/session", {}, 201)["session_id"]
            res = self.ask_global(sid_legacy, "青岚十二月样机评审里青岚样机交付核验怎么说的？")
            if res["status"] == "choose":
                res = self.api(
                    "POST",
                    "ask",
                    {"session_id": sid_legacy, "turn_id": res["turn_id"], "meeting_id": mids[0]},
                )
            shown_legacy = self.display_turn(sid_legacy, res)
            self.assertTrue(shown_legacy["citations"])
            self.assertNotIn("cards", receiver_b.calls[-1])
            self.assertIn("utterances", receiver_b.calls[-1])


class W04CliAndDesktopHostOptOutMatrixTests(unittest.TestCase):
    """T04.6: Full CLI subprocess + compiled Swift DesktopHost matrix and AudioHelper environment isolation."""

    @classmethod
    def setUpClass(cls):
        cls._swift_dir = tempfile.TemporaryDirectory(prefix="vera-w04-swift-")
        cls.swift_helper = cls._compile_desktop_host_env_probe(Path(cls._swift_dir.name))

    @classmethod
    def tearDownClass(cls):
        cls._swift_dir.cleanup()

    @staticmethod
    def _compile_desktop_host_env_probe(build_dir: Path) -> Path:
        native_dir = ROOT / "native"
        source = (native_dir / "Sources/DesktopHost/DesktopHost.swift").read_text(encoding="utf-8")
        marker = "\n@main\nstruct DesktopHostMain {"
        if source.count(marker) != 1:
            raise AssertionError("Expected exact DesktopHostMain entry marker in DesktopHost.swift")
        library_source = source.split(marker)[0].replace("import AudioCore\n", "")
        harness = """
extension DesktopController {
    @MainActor static func runW04EnvironmentProbe() async -> Int32 {
        let hostEnv = ProcessInfo.processInfo.environment
        let childEnv = Self.makeChildEnvironment(hostEnvironment: hostEnv)
        do {
            let backendEnv = try Self.makeBackendEnvironment(
                hostEnvironment: hostEnv,
                baseEnvironment: childEnv,
                bundleValue: { key in "synthetic-" + key }
            )
            let controller = DesktopController()
            if let initExec = hostEnv["W04_TEST_INIT_EXECUTABLE"], !initExec.isEmpty {
                do {
                    try await controller.runInitialization(
                        URL(fileURLWithPath: initExec),
                        environment: backendEnv
                    )
                    let okPayload: [String: Any] = [
                        "ok": true,
                        "failure_kind": controller.backendFailureKind,
                        "private_state_rejected": controller.privateStateRejected,
                    ]
                    let okData = try JSONSerialization.data(withJSONObject: okPayload, options: [.sortedKeys])
                    FileHandle.standardOutput.write(okData)
                    FileHandle.standardOutput.write(Data("\\n".utf8))
                    return 0
                } catch {
                    let errPayload: [String: Any] = [
                        "ok": false,
                        "error": error.localizedDescription,
                        "failure_kind": controller.backendFailureKind,
                        "private_state_rejected": controller.privateStateRejected,
                    ]
                    let errData = try JSONSerialization.data(withJSONObject: errPayload, options: [.sortedKeys])
                    FileHandle.standardOutput.write(errData)
                    FileHandle.standardOutput.write(Data("\\n".utf8))
                    return 3
                }
            }
            let initProcess = controller.makeInitializationProcess(
                URL(fileURLWithPath: "/usr/bin/true"),
                environment: backendEnv
            )
            let payload: [String: Any] = [
                "ok": true,
                "audio_helper_env": childEnv,
                "backend_env": backendEnv,
                "init_env": initProcess.environment ?? [:],
            ]
            let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
            FileHandle.standardOutput.write(data)
            FileHandle.standardOutput.write(Data("\\n".utf8))
            return 0
        } catch {
            let message = error.localizedDescription
            FileHandle.standardError.write(Data(("ValueError: " + message + "\\n").utf8))
            return 2
        }
    }
}

@main
struct W04DesktopEnvProbeMain {
    static func main() async {
        exit(await DesktopController.runW04EnvironmentProbe())
    }
}
"""
        fixture_swift = build_dir / "DesktopHostEnvProbe.swift"
        fixture_swift.write_text(library_source + "\n" + harness, encoding="utf-8")
        binary = build_dir / "DesktopHostEnvProbe"
        audio_core_files = sorted(str(p) for p in (native_dir / "Sources/AudioCore").glob("*.swift"))
        desktop_support_files = [
            str(native_dir / "Sources/DesktopHost/VeraRelease.swift"),
            str(native_dir / "Sources/DesktopHost/VeraUpdatePackage.swift"),
            str(native_dir / "Sources/DesktopHost/VeraUpdateInstaller.swift"),
            str(native_dir / "Sources/DesktopHost/OriginalSaveStaging.swift"),
            str(native_dir / "Sources/DesktopHost/SpeakerVault.swift"),
            str(native_dir / "Sources/DesktopHost/SpeakerMatcher.swift"),
            str(native_dir / "Sources/DesktopHost/SpeakerLocalCoordinator.swift"),
        ]
        cmd = [
            "swiftc",
            "-parse-as-library",
            "-swift-version",
            "5",
            "-target",
            "arm64-apple-macos26.0",
            *audio_core_files,
            *desktop_support_files,
            str(fixture_swift),
            "-o",
            str(binary),
        ]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if completed.returncode != 0:
            raise RuntimeError(f"Failed to compile DesktopHost env probe:\n{completed.stderr}")
        return binary

    def _run_swift_probe(self, extra_env: dict[str, str]):
        base = {
            "HOME": os.environ.get("HOME", "/tmp"),
            "USER": os.environ.get("USER", "synthetic"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "LANG": "zh_CN.UTF-8",
            "UNRELATED_HOST_SECRET": "synthetic-must-not-leak-to-backend-or-helper",
            "VERA_DISABLE_SUMMARY_REGENERATION": "0",
            "VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1",
        }
        base.update(extra_env)
        proc = subprocess.run([str(self.swift_helper)], env=base, capture_output=True, text=True, timeout=15)
        return proc

    def _prepare_workspace_with_card(self, state_dir: Path, output_root: Path, receiver_port: int) -> str:
        """Initialize an isolated workspace and seed one ready F08 rule card + recipient B consent."""
        env = {
            "HOME": str(state_dir.parent),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TMPDIR": str(state_dir.parent),
        }
        init_res = subprocess.run(
            [
                sys.executable,
                "-m",
                "live.workbench_cli",
                "init",
                "--state-dir",
                str(state_dir),
                "--output-root",
                str(output_root),
                "--env-file",
                str(state_dir / "absent.env"),
            ],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        creds = json.loads((state_dir / "credentials.json").read_text(encoding="utf-8"))
        owner_token = next(m["token"] for m in creds["members"] if m["role"] == "owner")

        # Seed 4 valid synthetic F08 cards (including exact 400-char rule & 120-char scope boundary)
        # directly through the real app APIs in-process before launching the isolated CLI/Desktop backend.
        from live_api import create_app

        with patch.dict(
            os.environ,
            {
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "ZSJH_LIVE_MODEL_USAGE_DB": str(state_dir / "model-usage.sqlite3"),
            },
            clear=False,
        ):
            app = create_app(
                state_dir / "workbench.sqlite3",
                {
                    "WORKBENCH_ROOT": output_root,
                    "WORKBENCH_SETTINGS_PATH": state_dir / "providers.json",
                },
            )
            wb = app.extensions["workbench"]
            try:
                owner = wb.store.authenticate(owner_token)
                client = app.test_client()
                headers = {"Authorization": f"Bearer {owner_token}"}
                cur_settings = client.get("/live/v2/settings", headers=headers).get_json()
                put_payload = {
                    "revision": cur_settings["revision"],
                    "model": {
                        "provider": "openai_compatible",
                        "name": "loopback-b",
                        "base_url": f"http://127.0.0.1:{receiver_port}",
                        "api_key": "synthetic-loopback-key",
                        "enabled": True,
                        "thinking": "disabled",
                        "max_tokens": None,
                        "token_parameter": "auto",
                    },
                    "search": {
                        **{
                            k: v
                            for k, v in cur_settings["search"].items()
                            if k not in {"api_key_configured", "effective_key_configured"}
                        },
                        "use_model_key": False,
                        "enabled": False,
                    },
                }
                put_res = client.put("/live/v2/settings", headers=headers, json=put_payload)
                self.assertEqual(put_res.status_code, 200, put_res.get_json())
                rid = wb.meeting_ask.current_recipient()["recipient_id"]

                # Exact 400-char rule and 120-char scope card + 3 more F08 cards (total 4 eligible -> capped at 3).
                exact_scope = "青岚样机核验条件" + ("丙" * 112)
                self.assertEqual(len(exact_scope), 120)
                exact_rule_prefix = f"{exact_scope}：青岚样机交付核验须附复核单"
                exact_rule = exact_rule_prefix + ("丁" * (400 - len(exact_rule_prefix)))
                self.assertEqual(len(exact_rule), 400)

                for idx, (rule_text, scope_text) in enumerate(
                    [
                        (exact_rule, exact_scope),
                        (F08_RULE_1, ""),
                        (F08_RULE_2, ""),
                        (F08_RULE_3, ""),
                    ],
                    1,
                ):
                    wb.business_memory.edit(
                        owner,
                        {
                            "kind": "rule",
                            "subject": "青岚样机",
                            "key": f"核验规则{idx}",
                            "scope": scope_text,
                            "text": rule_text,
                            "aliases": [],
                            "effective_on": "2026-12-01",
                            "pinned": idx <= 2,
                        },
                    )
                consent_res = client.put(
                    "/live/v2/settings/business-memory",
                    headers=headers,
                    json={"recipient_id": rid, "enabled": True, "artifact_contract": 1},
                )
                self.assertEqual(consent_res.status_code, 200, consent_res.get_json())
            finally:
                wb.store.close()
        return owner_token

    def _probe_running_server(self, port: int, owner_token: str, question: str):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(method, path, body=None):
            headers = {"Authorization": f"Bearer {owner_token}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
            )
            try:
                with opener.open(request, timeout=8) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        st_mem, mem_settings = req("GET", "/live/v2/settings/business-memory")
        self.assertEqual(st_mem, 200)
        st_sid, session_body = req("POST", "/live/v2/ask/session", {})
        self.assertEqual(st_sid, 201)
        st_ask, ask_body = req(
            "POST",
            "/live/v2/ask",
            {"session_id": session_body["session_id"], "question": question},
        )
        self.assertEqual(st_ask, 200, ask_body)
        return mem_settings, ask_body

    def test_loopback_wsgi_server_bind_skips_reverse_dns(self):
        """Loopback WSGI server bind must never block on socket.getfqdn reverse DNS lookups."""
        from live.workbench_cli import make_loopback_server

        def _forbid_getfqdn(*_args, **_kwargs):
            raise AssertionError("socket.getfqdn must not be called when binding 127.0.0.1")

        def _noop_wsgi(_environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        with patch.object(socket, "getfqdn", side_effect=_forbid_getfqdn):
            server = make_loopback_server(0, _noop_wsgi)
            try:
                self.assertEqual(server.server_name, "127.0.0.1")
                self.assertGreater(server.server_port, 0)
            finally:
                server.server_close()

    def test_t04_6_unit_validator_and_swift_audio_helper_isolation(self):
        """Verify AudioHelper never receives VERA_DISABLE_FINISHED_MEMORY_ASK and existing whitelist is not widened."""
        self.assertFalse(validate_finished_memory_ask_env({}))
        self.assertFalse(validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: "0"}))
        self.assertTrue(validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: "1"}))
        for bad in ("", " ", "true", "false", "2", "yes", "01", "1 "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: bad})

        for host_val in (None, "0", "1"):
            extra = {} if host_val is None else {FINISHED_MEMORY_ASK_DISABLE_ENV: host_val}
            proc = self._run_swift_probe(extra)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            helper_env = parsed["audio_helper_env"]
            backend_env = parsed["backend_env"]

            # AudioHelper NEVER receives VERA_DISABLE_FINISHED_MEMORY_ASK or any opt-out / runtime / secret keys.
            self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, helper_env)
            self.assertNotIn("VERA_DISABLE_SUMMARY_DIAGNOSTICS", helper_env)
            self.assertNotIn("VERA_DISABLE_SUMMARY_REGENERATION", helper_env)
            self.assertNotIn("UNRELATED_HOST_SECRET", helper_env)
            self.assertNotIn("UNRELATED_HOST_SECRET", backend_env)

            # Existing whitelist is NOT widened: VERA_DISABLE_SUMMARY_REGENERATION="0" is NOT forwarded,
            # while VERA_DISABLE_SUMMARY_DIAGNOSTICS="1" IS forwarded.
            self.assertNotIn("VERA_DISABLE_SUMMARY_REGENERATION", backend_env)
            self.assertEqual(backend_env.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS"), "1")

            if host_val is None:
                self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, backend_env)
                self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, parsed["init_env"])
            else:
                self.assertEqual(backend_env.get(FINISHED_MEMORY_ASK_DISABLE_ENV), host_val)
                self.assertEqual(parsed["init_env"].get(FINISHED_MEMORY_ASK_DISABLE_ENV), host_val)

        for invalid_val in ("true", "2", "yes", " ", ""):
            with self.subTest(desktop_invalid=invalid_val):
                proc = self._run_swift_probe({FINISHED_MEMORY_ASK_DISABLE_ENV: invalid_val})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", proc.stderr)

    def test_t04_6_full_matrix_across_cli_and_desktop_host(self):
        """T04.6 full matrix across both CLI and DesktopHost environment construction against loopback receiver B."""
        receiver = ThreadingHTTPServer(("127.0.0.1", 0), ask.CaptureModel)
        self.addCleanup(receiver.server_close)
        self.addCleanup(receiver.shutdown)
        receiver.calls, receiver.payloads = [], []
        receiver.on_call = lambda prompt: {"card_ids": [1, 2]}
        Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

        with tempfile.TemporaryDirectory(prefix="vera-t046-") as temp_root:
            root = Path(temp_root)
            state_dir = root / "state"
            output_root = root / "meetings"
            owner_token = self._prepare_workspace_with_card(state_dir, output_root, receiver.server_port)
            env_file = state_dir / "workbench.env"
            question = "青岚样机核验条件" + ("丙" * 112) + "下交付核验有什么规定？"

            valid_cases = [
                # (host_or_cli_env, file_value, expect_disabled)
                ("1", "0", True),
                ("1", None, True),
                ("0", "1", False),
                ("0", None, False),
                (None, "1", True),
                (None, "0", False),
                (None, None, False),
            ]

            for launcher in ("cli", "desktop_host"):
                for env_val, file_val, expect_disabled in valid_cases:
                    with self.subTest(launcher=launcher, env_val=env_val, file_val=file_val):
                        receiver.calls.clear()
                        receiver.payloads.clear()
                        if file_val is None:
                            env_file.unlink(missing_ok=True)
                        else:
                            env_file.write_text(
                                f"{FINISHED_MEMORY_ASK_DISABLE_ENV}={file_val}\n",
                                encoding="utf-8",
                            )
                            env_file.chmod(0o600)

                        if launcher == "desktop_host":
                            extra = {
                                "VERA_WORKBENCH_STATE_DIR": str(state_dir),
                                "VERA_WORKBENCH_OUTPUT_ROOT": str(output_root),
                            }
                            if env_val is not None:
                                extra[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val
                            probe = self._run_swift_probe(extra)
                            self.assertEqual(probe.returncode, 0, probe.stderr)
                            parsed = json.loads(probe.stdout)
                            self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, parsed["audio_helper_env"])
                            child_env = dict(parsed["backend_env"])
                        else:
                            child_env = {
                                "HOME": str(root),
                                "PATH": "/usr/bin:/bin",
                                "TMPDIR": str(root),
                            }
                            if env_val is not None:
                                child_env[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val
                        # Allow loopback receiver in synthetic network check without altering VERA_DISABLE_FINISHED_MEMORY_ASK.
                        child_env["ZSJH_ALLOW_LOOPBACK_PROVIDER"] = "true"
                        child_env["ZSJH_WB_MODEL_APPROVED"] = "true"

                        proc = subprocess.Popen(
                            [
                                sys.executable,
                                "-X",
                                "faulthandler",
                                "-m",
                                "live.workbench_cli",
                                "serve",
                                "--state-dir",
                                str(state_dir),
                                "--env-file",
                                str(env_file),
                                "--output-root",
                                str(output_root),
                                "--port",
                                "0",
                                "--desktop",
                            ],
                            cwd=str(ROOT),
                            env=child_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        try:
                            ready = select.select([proc.stdout], [], [], 20)[0]
                            if not ready:
                                if proc.poll() is None:
                                    proc.send_signal(signal.SIGABRT)
                                try:
                                    out, err = proc.communicate(timeout=5)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                                    out, err = proc.communicate(timeout=5)
                                self.fail(
                                    f"serve handshake timeout (rc={proc.returncode}, stdout={out[-400:]!r}):\n"
                                    f"{err[-2000:]}"
                                )
                            line = proc.stdout.readline()
                            if not line:
                                _, err = proc.communicate(timeout=5)
                                self.fail(f"serve exited before ready (rc={proc.returncode}):\n{err[-2000:]}")
                            handshake = json.loads(line)
                            self.assertEqual(handshake["type"], "ready")
                            mem_settings, ask_body = self._probe_running_server(
                                handshake["port"], owner_token, question
                            )
                            if expect_disabled:
                                self.assertFalse(mem_settings["artifact_ask_available"])
                                self.assertEqual(len(receiver.calls), 0)
                                self.assertNotEqual(ask_body["status"], "answered")
                            else:
                                self.assertTrue(mem_settings["artifact_ask_available"])
                                self.assertEqual(len(receiver.calls), 1)
                                cards = receiver.calls[0]["cards"]
                                self.assertEqual(len(cards), 3)
                                self.assertTrue(any(len(c["rule"]) == 400 and len(c["scope"]) == 120 for c in cards))
                                self.assertTrue(all(len(c["rule"]) <= 400 and len(c["scope"]) <= 120 for c in cards))
                                self.assertEqual(ask_body["status"], "answered")
                        finally:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5)
                            if proc.stdout:
                                proc.stdout.close()
                            if proc.stderr:
                                proc.stderr.close()

            # First-boot initialization regression: when credentials.json does not exist yet and
            # workbench.env contains a malformed value (e.g. 'true'), explicit DesktopHost/CLI '0' or '1'
            # passed to `init` via backendEnvironment MUST override workbench.env and succeed!
            for explicit_override in ("0", "1"):
                with self.subTest(first_boot_init_override=explicit_override):
                    fresh_state = root / f"fresh-init-{explicit_override}"
                    fresh_state.mkdir(mode=0o700)
                    fresh_env_file = fresh_state / "workbench.env"
                    fresh_env_file.write_text(
                        f"{FINISHED_MEMORY_ASK_DISABLE_ENV}=true\n",
                        encoding="utf-8",
                    )
                    fresh_env_file.chmod(0o600)
                    probe = self._run_swift_probe(
                        {
                            "VERA_WORKBENCH_STATE_DIR": str(fresh_state),
                            FINISHED_MEMORY_ASK_DISABLE_ENV: explicit_override,
                        }
                    )
                    self.assertEqual(probe.returncode, 0, probe.stderr)
                    parsed_probe = json.loads(probe.stdout)
                    self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, parsed_probe["audio_helper_env"])
                    init_env = dict(parsed_probe["init_env"])
                    self.assertEqual(init_env.get(FINISHED_MEMORY_ASK_DISABLE_ENV), explicit_override)
                    init_proc = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "live.workbench_cli",
                            "init",
                            "--state-dir",
                            str(fresh_state),
                            "--env-file",
                            str(fresh_env_file),
                            "--output-root",
                            str(root / f"fresh-out-{explicit_override}"),
                        ],
                        cwd=str(ROOT),
                        env=init_env,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
                    self.assertTrue((fresh_state / "credentials.json").is_file())

            # P2-1 regression: First boot (no credentials.json), host env unset, and workbench.env contains
            # malformed VERA_DISABLE_FINISHED_MEMORY_ASK=true -> DesktopHost.runInitialization must read stderr
            # ValueError / exit 2, set backendFailureKind == 'ValueError', and report configuration error
            # (NOT directory permission error and NOT privateStateRejected)!
            wrapper = root / "zsjh-workbench-backend-stub.sh"
            wrapper.write_text(
                f"#!/bin/sh\ncd {str(ROOT)!r} && exec {str(sys.executable)!r} -m live.workbench_cli \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o700)

            bad_init_state = root / "fresh-init-bad-envfile"
            bad_init_state.mkdir(mode=0o700)
            bad_init_env = bad_init_state / "workbench.env"
            bad_init_env.write_text(f"{FINISHED_MEMORY_ASK_DISABLE_ENV}=true\n", encoding="utf-8")
            bad_init_env.chmod(0o600)

            bad_init_probe = self._run_swift_probe(
                {
                    "VERA_WORKBENCH_STATE_DIR": str(bad_init_state),
                    "VERA_WORKBENCH_OUTPUT_ROOT": str(root / "fresh-out-bad-envfile"),
                    "W04_TEST_INIT_EXECUTABLE": str(wrapper),
                }
            )
            self.assertEqual(bad_init_probe.returncode, 3, bad_init_probe.stderr)
            bad_init_result = json.loads(bad_init_probe.stdout)
            self.assertFalse(bad_init_result["ok"])
            self.assertEqual(bad_init_result["failure_kind"], "ValueError")
            self.assertFalse(bad_init_result["private_state_rejected"])
            self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", bad_init_result["error"])
            self.assertNotIn("目录权限", bad_init_result["error"])
            self.assertFalse((bad_init_state / "credentials.json").exists())

            # Verify exit code 78 (symlink state dir) STILL routes to rejectPrivateState() and original message!
            real_target = root / "real-private-state"
            real_target.mkdir(mode=0o700)
            symlink_state = root / "symlink-private-state"
            symlink_state.symlink_to(real_target)
            priv_probe = self._run_swift_probe(
                {
                    "VERA_WORKBENCH_STATE_DIR": str(symlink_state),
                    "VERA_WORKBENCH_OUTPUT_ROOT": str(root / "fresh-out-symlink"),
                    "W04_TEST_INIT_EXECUTABLE": str(wrapper),
                }
            )
            self.assertEqual(priv_probe.returncode, 3, priv_probe.stderr)
            priv_result = json.loads(priv_probe.stdout)
            self.assertFalse(priv_result["ok"])
            self.assertTrue(priv_result["private_state_rejected"])
            self.assertIn("目录权限", priv_result["error"])

            # Invalid explicit values in CLI env, DesktopHost env, or isolated workbench.env must all log error & stop.
            invalid_cases = [
                ("cli", "true", "1"),
                ("cli", "2", "0"),
                ("cli", "yes", None),
                ("cli", " ", "1"),
                ("cli", None, "true"),
                ("cli", None, "2"),
                ("desktop_host", "true", "1"),
                ("desktop_host", "2", None),
                ("desktop_host", " ", "0"),
                ("desktop_host", None, "yes"),
            ]
            for launcher, env_val, file_val in invalid_cases:
                with self.subTest(invalid_launcher=launcher, env_val=env_val, file_val=file_val):
                    receiver.calls.clear()
                    if file_val is None:
                        env_file.unlink(missing_ok=True)
                    else:
                        env_file.write_text(
                            f"{FINISHED_MEMORY_ASK_DISABLE_ENV}={file_val}\n",
                            encoding="utf-8",
                        )
                        env_file.chmod(0o600)

                    if launcher == "desktop_host" and env_val is not None:
                        probe = self._run_swift_probe({FINISHED_MEMORY_ASK_DISABLE_ENV: env_val})
                        self.assertEqual(probe.returncode, 2)
                        self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", probe.stderr)
                        self.assertEqual(len(receiver.calls), 0)
                        continue

                    child_env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "TMPDIR": str(root)}
                    if launcher == "desktop_host":
                        probe = self._run_swift_probe({})
                        self.assertEqual(probe.returncode, 0)
                        child_env = dict(json.loads(probe.stdout)["backend_env"])
                    elif env_val is not None:
                        child_env[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val

                    res = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "live.workbench_cli",
                            "serve",
                            "--state-dir",
                            str(state_dir),
                            "--env-file",
                            str(env_file),
                            "--output-root",
                            str(output_root),
                            "--port",
                            "0",
                            "--desktop",
                        ],
                        cwd=str(ROOT),
                        env=child_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 2)
                    self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", res.stderr)
                    self.assertEqual(len(receiver.calls), 0)


if __name__ == "__main__":
    unittest.main()
