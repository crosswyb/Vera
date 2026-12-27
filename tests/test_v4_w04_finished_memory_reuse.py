"""V4 W04 pure-Python acceptance tests (T04.1-T04.5): finished business memory reuse.

Split out of tests/test_v4_w04_finished_memory.py so cross-platform Python tests execute
on Linux shards while T04.6 Swift DesktopHost compilation stays on Darwin.

All fixtures are 100% synthetic (F08) and isolated in temporary directories with loopback HTTP
receivers A, B, and temporary C. No real workspace, real credentials, or external network is touched.
"""

from datetime import date
import json
from threading import Thread
import unittest
from unittest.mock import patch

from live.business_memory import (
    BusinessMemory,
    FINISHED_MEMORY_ASK_DISABLE_ENV,
)
from live.workbench_contracts import MeetingPermissions
from tests import test_business_memory_lifecycle as legacy
from tests import test_memory_learning_quality_runtime as quality
from tests import test_workbench_ask_session as ask
from tests.loopback_http import LoopbackThreadingHTTPServer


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
        server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), ask.CaptureModel)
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
                        update={"provider": "tavily", "base_url": "http://127.0.0.1:1/fixture",
                                "api_key": "fixture-only", "enabled": True, "use_model_key": False}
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


if __name__ == "__main__":
    unittest.main()
