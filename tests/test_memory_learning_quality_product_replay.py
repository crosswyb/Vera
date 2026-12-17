"""Join the product learning path and offline evaluator using synthetic text."""

import json
import unittest
from datetime import datetime
from time import monotonic, time
from unittest.mock import patch

from live.meeting_ask import HistoryGrant, MeetingAsk
from live.meeting_archive import final_segments
from live.workbench_contracts import TranscriptCorrection
from tests.test_workbench_ask_session import CaptureModel
from tests import test_memory_learning_quality_runtime as runtime_fixture
from tools import evaluate_memory_learning_quality as evaluation
from tools.replay_memory_ask import OracleAlias, ask_replay_versions, replay_ask_pair


ANSWER_SYSTEM = "只用提供的记忆回答，返回答案文字及支持它的来源编号。证据不足时说明未确定。"
CORE_QUESTION = "星桥项目先做哪一步？"
FOLLOW_UP = "星桥项目归档时由谁登记哪份材料？"
UNKNOWN_MATERIAL = "记忆没有确定登记人和材料。"


def respond(prompt):
    if "question" in prompt:
        entry, = prompt["memories"]
        if prompt["question"] == CORE_QUESTION:
            return {"text": entry["core"], "cited_sources": entry["sources"]}
        detail = next(iter(entry["details"]), None)
        return ({"text": detail["text"], "cited_sources": detail["sources"]} if detail
                else {"text": UNKNOWN_MATERIAL, "cited_sources": []})
    if "candidate" in prompt or "summary_hints" in prompt:
        return runtime_fixture.MemoryQualityRuntimeTest.default_reply(prompt)
    first = runtime_fixture.evidence_id(prompt, runtime_fixture.OPENING)
    return {"entries": [runtime_fixture.draft(runtime_fixture.OPENING, [first])] if first else []}


class MemoryLearningQualityProductReplayTest(unittest.TestCase):
    def test_workbench_learning_outputs_flow_into_one_frozen_blind_comparison(self):
        fixture = runtime_fixture.MemoryQualityRuntimeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.model_reply = respond
        fixture.model.payloads = []
        fixture.wb.capabilities["memory_learning_quality_trial"] = False
        opening, final, material = runtime_fixture.OPENING, runtime_fixture.LATER, runtime_fixture.MATERIAL
        meeting = fixture.meeting([opening, final, material])
        with fixture.store.transaction() as db:
            record = fixture.store._get(db, "wb_meeting", meeting)
            transcript = final_segments(fixture.wb, db, record)
        case_time = int(record["ended_at"])
        source_by_text = {
            row["text"]: evaluation.Source(
                id=f"source-{index}", meeting=meeting, recording=None, kind="transcript",
                locator=evaluation.fingerprint(row["segment_id"]), version=row["revision"],
                digest=evaluation.fingerprint(row["text"]), available_at=int(row["received_at"]),
            )
            for index, row in enumerate(transcript, 1)
        }
        source_by_locator = {source.locator: source for source in source_by_text.values()}
        final_source, material_source = source_by_text[final].id, source_by_text[material].id
        recipient = evaluation.Recipient(mode="local_model", identity=fixture.recipient)
        model_config = evaluation.fingerprint(fixture.runtime.model.config.public())
        settings = evaluation.Settings(
            extraction=recipient, answering=recipient, extraction_config=model_config,
            answer_config=model_config, answer_prompt=evaluation.fingerprint(ANSWER_SYSTEM),
            max_requests=20, max_input_bytes=100_000,
        )
        case = evaluation.Case(
            id="archive-order", meeting=meeting, split="holdout", as_of=case_time,
            sources=[source.id for source in source_by_text.values()],
            expectations=[evaluation.Expectation(id="order", kind="decision", judgment=final, evidence=[final_source])],
            questions=[
                evaluation.Question(id="first", kind="core", prompt=CORE_QUESTION, expected=final,
                                    evidence=[final_source], as_of=case_time),
                evaluation.Question(id="record", kind="follow_up", prompt=FOLLOW_UP, expected=material,
                                    evidence=[material_source], as_of=case_time, expectation="order"),
            ],
        )
        dataset = evaluation.Dataset(
            scope="synthetic", settings=settings, cases=[case], sources=list(source_by_text.values()),
            baseline_revision=evaluation.fingerprint("product learning before quality trial"),
            candidate_revision=evaluation.fingerprint("product learning with quality trial"),
            minimum_holdout_meetings=1, minimum_expectations={"decision": 1},
            minimum_questions={"core": 1, "follow_up": 1},
        )
        evaluation.preflight(dataset)
        frozen = evaluation.record_hash(dataset)

        def collect():
            start, offset = monotonic(), len(fixture.model.calls)
            fixture.drain()
            calls, payloads = fixture.model.calls[offset:], fixture.model.payloads[offset:]
            elapsed = round((monotonic() - start) * 1000)
            sent = {source_by_text[part["text"]].id for call in calls for part in call["segments"]}
            source_status, = fixture.memory.settings(fixture.owner, fixture.recipient)["sources"]
            self.assertEqual(source_status["status"], "done")
            row, = fixture.rows()
            self.assertEqual(row["status"], "ready")
            return row, sent, payloads, elapsed

        def cited(refs):
            resolved = []
            for ref in refs:
                source = source_by_locator[evaluation.fingerprint(ref["segment_id"])]
                self.assertEqual((ref["meeting_id"], ref["revision"]), (source.meeting, source.version))
                resolved.append(source.id)
            return resolved

        baseline = collect()
        fixture.wb.capabilities["memory_learning_quality_trial"] = True
        fixture.memory.backfill(fixture.owner, fixture.recipient, [meeting])
        reviewed = collect()
        self.assertEqual(baseline[0]["text"], opening)
        self.assertEqual(reviewed[0]["text"], final)
        self.assertEqual([item["text"] for item in reviewed[0]["details"]], [material])

        runs = []
        answer_offsets = len(fixture.model.payloads)
        for variant in evaluation.VARIANTS:
            row, sent, extraction_payloads, extraction_ms = baseline if variant == "baseline" else reviewed
            entry = evaluation.Entry(
                id=row["id"], candidate_revision=evaluation.fingerprint(row), core=row["text"],
                sources=cited(row["sources"]),
                details=[evaluation.Detail(text=detail["text"], sources=cited(detail["sources"]))
                         for detail in row.get("details", [])] if variant == "detailed" else [],
            )
            start, offset = monotonic(), len(fixture.model.payloads)
            answers = []
            for question in case.questions:
                reply = fixture.runtime.model.call(ANSWER_SYSTEM, {
                    "question": question.prompt, "memories": [entry.model_dump(include={"core", "sources", "details"})],
                })
                answers.append(evaluation.Answer(
                    question=question.id, text=reply["text"], cited_sources=reply["cited_sources"],
                    prompt_sources=[], entries=[entry.id],
                ))
            payloads = [*extraction_payloads, *fixture.model.payloads[offset:]]
            runs.append(evaluation.Run(
                variant=variant, freeze=frozen, settings=settings,
                algorithm_revision=dataset.baseline_revision if variant == "baseline" else dataset.candidate_revision,
                cases=[evaluation.CaseRun(
                    case=case.id, status="completed", extraction_sources=sorted(sent), entries=[entry],
                    answers=answers, requests=len(payloads), elapsed_ms=extraction_ms + round((monotonic() - start) * 1000),
                    input_bytes=sum(len(message["content"].encode()) for payload in payloads for message in payload["messages"]),
                )],
            ))

        answer_payloads = fixture.model.payloads[answer_offsets:]
        self.assertEqual(len(answer_payloads), 6)
        self.assertTrue(all(payload["messages"][0]["content"] == ANSWER_SYSTEM for payload in answer_payloads))
        self.assertEqual({payload["model"] for payload in fixture.model.payloads}, {fixture.runtime.model.config.name})
        seed = evaluation.fingerprint("product replay blind seed")
        packet, _ = evaluation.build_packet(dataset, runs, seed)
        packet_hash = evaluation.fingerprint(packet)
        key = evaluation.PacketKey(seed=seed, packet=packet_hash, runs=evaluation.run_fingerprint(runs))
        serialized_packet = json.dumps(packet)
        for secret in (*evaluation.VARIANTS, seed, fixture.recipient, baseline[0]["id"], reviewed[0]["id"]):
            self.assertNotIn(secret, serialized_packet)

        questions = {question.id: question for question in case.questions}
        judgments = []
        for result in packet["cases"][0]["versions"]:
            entry, = result["entries"]
            mistake = entry["text"].startswith(opening)
            answer_grades = []
            for answer in result["answers"]:
                expected = questions[answer["question"]]
                answer_grades.append(evaluation.AnswerJudgment(
                    question=expected.id, correct=answer["text"] == expected.expected,
                    complete_evidence=answer["sources"] == expected.evidence, issues=[],
                ))
            judgments.append(evaluation.Judgment(
                blind_id=result["blind_id"],
                entries=[evaluation.EntryJudgment(
                    id=entry["id"], expectation="order", outcome="wrong" if mistake else "correct",
                    complete_evidence=not mistake, issues=["stale_decision"] if mistake else [],
                )],
                answers=answer_grades,
            ))
        report = evaluation.score(dataset, runs, key, evaluation.Review(packet=packet_hash, judgments=judgments))
        self.assertEqual(report["detailed_comparison"]["case-1"]["new_follow_up_correct"], [2])
        self.assertEqual(report["detailed_comparison"]["case-1"]["answer_regressions"], [])
        self.assertTrue(report["concise_pass"])
        self.assertTrue(report["detailed_pass"])
        self.assertEqual(report["real_semantic_status"], "not_run")
        self.assertFalse(report["selectable"])


class MemoryAskProductReplayTest(unittest.TestCase):
    canonical = "aqueduct"
    alias = "zephir"
    alias_quote = "正式确定，内部称呼 zephir 指的是 aqueduct。"
    archive_quote = "aqueduct 最终决定由资料组登记清单。"

    def setUp(self):
        self.fixture = fixture = runtime_fixture.MemoryQualityRuntimeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.wb, self.owner = fixture.wb, fixture.owner
        fixture.model.payloads = []
        fixture.model_reply = self.reply
        self.hint_meeting = fixture.meeting([self.alias_quote])
        self.archive_meeting = fixture.meeting([self.archive_quote])
        fixture.drain()
        self.assertTrue(any(row["kind"] == "term" for row in fixture.rows()))
        self.grant(self.hint_meeting, True)
        self.grant(self.archive_meeting, True)
        self.hint_source = self.source(self.hint_meeting, "hint")
        self.archive_source = self.source(self.archive_meeting, "archive")
        fixture.model.payloads.clear()

    def reply(self, prompt):
        if "utterances" in prompt:
            return CaptureModel.reply(prompt)
        ref = runtime_fixture.evidence_id(prompt, self.alias_quote)
        entry = {"kind": "term", "subject": self.canonical, "key": self.canonical,
                 "text": self.alias_quote, "aliases": [self.alias], "confidence": "explicit",
                 "change": "new", "evidence_ids": [ref]}
        if "candidate" in prompt:
            return {"verdict": "confirmed", "entry": entry, "details": []}
        return {"entries": [entry] if ref else []}

    def grant(self, meeting, allowed):
        self.wb.meeting_ask.set_history_grant(
            self.owner, meeting, HistoryGrant(allowed=allowed, recipient_id=self.fixture.recipient))

    def source(self, meeting, label, position=0):
        with self.wb.store.transaction() as db:
            record = self.wb.store._get(db, "wb_meeting", meeting)
            part = final_segments(self.wb, db, record)[position]
        return evaluation.Source(
            id=label, meeting=meeting, recording=None, kind="transcript",
            locator=evaluation.fingerprint(part["segment_id"]), version=part["revision"],
            digest=evaluation.fingerprint(part["text"]), available_at=int(part["received_at"]))

    def question(self, qid="original", *, kind="alias", prompt="zephir？", hints=True, scope=None):
        return evaluation.AskQuestion(
            id=qid, session="conversation", kind=kind, prompt=prompt, expected=self.archive_quote,
            as_of=int(time()), scope=scope, archive_sources=[self.archive_source.id],
            hint_sources=[self.hint_source.id] if hints else [], evidence=[self.archive_source.id])

    def dataset(self, *questions, sources=None, max_requests=2, oracle_aliases=()):
        retrieval, revision = ask_replay_versions(self.wb, self.owner, oracle_aliases=oracle_aliases)
        return evaluation.AskDataset(
            scope="synthetic", recipient=evaluation.Recipient(mode="local_model", identity=self.fixture.recipient),
            retrieval_config=retrieval, memory_revision=revision, max_requests=max_requests,
            max_input_bytes=100_000, max_extra_elapsed_ms=5_000, questions=list(questions),
            sources=sources or [self.hint_source, self.archive_source])

    def replay(self, *questions):
        return replay_ask_pair(self.wb, self.owner, self.dataset(*questions))

    def oracle(self):
        return OracleAlias(source=self.hint_source.id, alias=self.alias, canonical=self.canonical,
                           start=0, end=len(self.alias_quote))

    def test_oracle_seeds_only_the_isolated_pair_and_cites_the_answer_archive(self):
        alias = self.oracle()
        with self.wb.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_business_memory_entry'")
        before = ask_replay_versions(self.wb, self.owner)
        questions = (self.question(), self.question("follow", kind="follow_up", prompt="那谁负责？"))
        dataset = self.dataset(*questions, oracle_aliases=[alias])
        direct, memory = replay_ask_pair(self.wb, self.owner, dataset, oracle_aliases=[alias])
        self.assertEqual([turn.state for turn in direct.turns], ["local", "local"])
        self.assertEqual([turn.state for turn in memory.turns], ["answered", "answered"])
        self.assertTrue(all(run.freeze == evaluation.record_hash(dataset) for run in (direct, memory)))
        self.assertTrue(all(turn.hint_sources == ["hint"] and turn.cited_sources == ["archive"]
                            for turn in memory.turns))
        sent = [json.loads(payload["messages"][1]["content"]) for payload in self.fixture.model.payloads]
        self.assertEqual([[entry["quote"] for entry in payload["utterances"]] for payload in sent],
                         [[self.archive_quote], [self.archive_quote]])
        self.assertNotIn(self.alias_quote, json.dumps(sent, ensure_ascii=False))
        runs = [direct, memory]
        seed = evaluation.fingerprint("oracle-test")
        packet, blind_turns = evaluation.build_ask_packet(dataset, runs, seed)
        packet_digest = evaluation.fingerprint(packet)
        key = evaluation.PacketKey(seed=seed, packet=packet_digest, runs=evaluation.ask_run_fingerprint(runs))
        review = evaluation.AskReview(packet=packet_digest, judgments=[
            evaluation.AskJudgment(blind_id=blind_id, correct=arm == "memory", complete_evidence=arm == "memory",
                                   uncertainty_retained=True, issues=[])
            for blind_id, (_, _, arm, _) in blind_turns.items()])
        report = evaluation.score_ask(dataset, runs, key, review)
        self.assertEqual(report["gains"], [1, 2])
        self.assertEqual(report["regressions"], [])
        self.assertFalse(report["selectable"])
        self.assertEqual(ask_replay_versions(self.wb, self.owner), before)

    def test_oracle_rejects_changed_manifest_and_unavailable_evidence_without_dispatch(self):
        alias = self.oracle()
        question = self.question()
        dataset = self.dataset(question, oracle_aliases=[alias])
        changed = alias.model_copy(update={"end": alias.end - 1})
        stale = self.hint_source.model_copy(update={"digest": evaluation.fingerprint("另一版转录")})
        future = self.hint_source.model_copy(update={"available_at": question.as_of + 1})
        for freeze, manifest, message in (
            (dataset, [changed], "baseline differs"),
            (dataset.model_copy(update={"sources": [stale, self.archive_source]}), [alias], "transcript revision"),
            (dataset.model_copy(update={"sources": [future, self.archive_source]}), [alias], "future or retired"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                replay_ask_pair(self.wb, self.owner, freeze, oracle_aliases=manifest)
        self.assertEqual(self.fixture.model.payloads, [])

    def test_oracle_reports_no_eligible_hint_after_product_history_revocation(self):
        alias = self.oracle()
        self.grant(self.hint_meeting, False)
        dataset = self.dataset(self.question(), oracle_aliases=[alias])
        with self.assertRaisesRegex(ValueError, "no Oracle alias passed product Ask eligibility"):
            replay_ask_pair(self.wb, self.owner, dataset, oracle_aliases=[alias])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_oracle_requires_real_permission_for_the_hint_before_copying_the_archive(self):
        alias = self.oracle()
        question = self.question()
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.archive_meeting)
        label = [meeting["title"], datetime.fromtimestamp(meeting["created_at"]).date().isoformat()]
        dataset = self.dataset(question, oracle_aliases=[alias]).model_copy(update={
            "scope": "real", "meeting_labels": {self.archive_meeting: evaluation.fingerprint(label)}})
        authorization = evaluation.AskAuthorization(
            purpose="memory_ask_recall", dataset=evaluation.record_hash(dataset), expires_at=int(time()) + 60,
            grants=[evaluation.AskGrant(source=source.id, digest=source.digest, purpose=purpose, recipient=recipient)
                    for source, purpose, recipient in ((self.archive_source, "ask_archive", dataset.recipient),
                    (self.archive_source, "local_review", None), (self.hint_source, "local_review", None))])
        with patch("tools.replay_memory_ask._oracle_copy") as copy:
            with self.assertRaisesRegex(ValueError, "missing a source, purpose or recipient"):
                replay_ask_pair(self.wb, self.owner, dataset, authorization, oracle_aliases=[alias])
        copy.assert_not_called()
        self.assertEqual(self.fixture.model.payloads, [])

        authorized_grant = evaluation.AskGrant(source=self.hint_source.id, digest=self.hint_source.digest,
                                               purpose="ask_memory", recipient=dataset.recipient)
        authorization.grants.append(authorized_grant)
        direct, memory = replay_ask_pair(self.wb, self.owner, dataset, authorization, oracle_aliases=[alias])
        self.assertEqual([direct.turns[0].state, memory.turns[0].state], ["local", "answered"])
        self.assertEqual(memory.turns[0].hint_sources, [self.hint_source.id])
        self.assertNotIn(meeting["title"], json.dumps(self.fixture.model.payloads, ensure_ascii=False))

        self.fixture.model.payloads.clear()
        self.fixture.meeting(["这是冻结范围之外的会议。"])
        retrieval, revision = ask_replay_versions(self.wb, self.owner, oracle_aliases=[alias])
        dataset = dataset.model_copy(update={"retrieval_config": retrieval, "memory_revision": revision})
        authorization = authorization.model_copy(update={"dataset": evaluation.record_hash(dataset)})
        with self.assertRaisesRegex(ValueError, "only the approved meetings"):
            replay_ask_pair(self.wb, self.owner, dataset, authorization, oracle_aliases=[alias])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_learned_alias_only_retrieves_and_cites_frozen_archive_with_followup(self):
        direct, memory = self.replay(self.question(), self.question("follow", kind="follow_up", prompt="那谁负责？"))
        self.assertEqual([turn.state for turn in direct.turns], ["local", "local"])
        self.assertEqual([turn.state for turn in memory.turns], ["answered", "answered"])
        self.assertTrue(all(turn.requests == 1 and turn.input_bytes > 0 for turn in memory.turns))
        self.assertTrue(all(turn.cited_sources == ["archive"] and turn.prompt_sources == ["archive"]
                            and turn.hint_sources == ["hint"] for turn in memory.turns))
        sent = [json.loads(payload["messages"][1]["content"]) for payload in self.fixture.model.payloads]
        self.assertEqual([[entry["quote"] for entry in payload["utterances"]] for payload in sent],
                         [[self.archive_quote], [self.archive_quote]])
        self.assertNotIn(self.alias_quote, json.dumps(sent, ensure_ascii=False))
        self.assertEqual(sent[1]["topic_from_user"], "zephir？")
        with self.wb.store.transaction() as db:
            self.assertEqual(self.wb.store._all(db, "wb_ask_session"), [])

    def test_without_hints_and_with_configured_alias_both_arms_use_same_product_path(self):
        for turn in self.replay(self.question(hints=False)):
            self.assertEqual((turn.turns[0].state, turn.turns[0].requests), ("local", 0))
        self.wb.memory_preferences.create(self.owner, {"kind": "alias", "key": self.alias, "value": self.canonical})
        direct, memory = self.replay(self.question())
        self.assertEqual(direct.turns[0].model_dump(exclude={"elapsed_ms"}),
                         memory.turns[0].model_dump(exclude={"elapsed_ms"}))
        self.assertEqual((memory.turns[0].state, memory.turns[0].cited_sources, memory.turns[0].hint_sources),
                         ("answered", ["archive"], []))

    def test_followup_cannot_inherit_a_meeting_found_with_an_unavailable_hint(self):
        _, memory = self.replay(
            self.question(), self.question("follow", kind="follow_up", prompt="那谁负责？", hints=False))
        self.assertEqual([(turn.state, turn.hint_sources, turn.requests) for turn in memory.turns],
                         [("answered", ["hint"], 1), ("local", [], 0)])
        self.assertEqual(len(self.fixture.model.payloads), 1)

    def test_archive_cannot_use_a_meeting_which_closed_after_the_freeze(self):
        self.wb.memory_preferences.create(self.owner, {"kind": "alias", "key": self.alias, "value": self.canonical})
        question = self.question(hints=False)
        with self.wb.store.transaction() as db:
            record = self.wb.store._get(db, "wb_meeting", self.archive_meeting)
            record["ended_at"] = question.as_of + 120
            self.wb._save(db, record)
        runs = self.replay(question)
        self.assertEqual([run.turns[0].state for run in runs], ["local", "local"])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_real_replay_refuses_a_meeting_label_outside_the_authorized_snapshot(self):
        question = self.question(kind="single", prompt="aqueduct？", hints=False, scope=self.archive_meeting)
        dataset = self.dataset(question, sources=[self.archive_source]).model_copy(update={
            "scope": "real", "meeting_labels": {
                self.archive_meeting: evaluation.fingerprint(["编号会议", "2026-11-29"])}})
        auth = evaluation.AskAuthorization(
            purpose="memory_ask_recall", dataset=evaluation.record_hash(dataset), expires_at=int(time()) + 60,
            grants=[evaluation.AskGrant(source="archive", digest=self.archive_source.digest, purpose=purpose,
                                        recipient=recipient) for purpose, recipient in (
                ("local_review", None), ("ask_archive", dataset.recipient))])
        runs = replay_ask_pair(self.wb, self.owner, dataset, auth)
        self.assertEqual([(run.turns[0].state, run.turns[0].requests) for run in runs],
                         [("failed", 0), ("failed", 0)])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_real_replay_sends_only_redacted_meeting_context(self):
        question = self.question(kind="single", prompt="aqueduct？", hints=False, scope=self.archive_meeting)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.archive_meeting)
            raw_title = meeting["title"]
            raw_date = datetime.fromtimestamp(meeting["created_at"]).date().isoformat()
        dataset = self.dataset(question, sources=[self.archive_source]).model_copy(update={
            "scope": "real", "meeting_labels": {
                self.archive_meeting: evaluation.fingerprint([raw_title, raw_date])}})
        auth = evaluation.AskAuthorization(
            purpose="memory_ask_recall", dataset=evaluation.record_hash(dataset), expires_at=int(time()) + 60,
            grants=[evaluation.AskGrant(source="archive", digest=self.archive_source.digest, purpose=purpose,
                                        recipient=recipient) for purpose, recipient in (
                ("local_review", None), ("ask_archive", dataset.recipient))])

        runs = replay_ask_pair(self.wb, self.owner, dataset, auth)
        self.assertEqual([run.turns[0].state for run in runs], ["answered", "answered"])
        payload = json.dumps(self.fixture.model.payloads, ensure_ascii=False)
        self.assertNotIn(raw_title, payload)
        self.assertNotIn(raw_date, payload)
        self.assertIn("冻结会议", payload)

    def test_real_replay_can_report_no_frozen_evidence_in_selected_meeting(self):
        question = self.question(kind="uncertainty", prompt="由谁负责？", hints=False,
                                 scope=self.archive_meeting).model_copy(
            update={"archive_sources": [], "evidence": [], "expected": None})
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.archive_meeting)
        label = [meeting["title"], datetime.fromtimestamp(meeting["created_at"]).date().isoformat()]
        dataset = self.dataset(question).model_copy(update={"scope": "real", "sources": [], "meeting_labels": {
            self.archive_meeting: evaluation.fingerprint(label)}})
        auth = evaluation.AskAuthorization(purpose="memory_ask_recall", dataset=evaluation.record_hash(dataset),
                                           expires_at=int(time()) + 60, grants=[])
        runs = replay_ask_pair(self.wb, self.owner, dataset, auth)
        self.assertEqual([(run.turns[0].state, run.turns[0].requests) for run in runs],
                         [("local", 0), ("local", 0)])

    def test_revocation_before_dispatch_reprepares_without_the_hint(self):
        original = MeetingAsk._complete

        def revoke(ask, principal, session, turn, **kwargs):
            if turn.replay_hints:
                self.grant(self.hint_meeting, False)
            return original(ask, principal, session, turn, **kwargs)

        with patch.object(MeetingAsk, "_complete", revoke):
            direct, memory = self.replay(self.question())
        self.assertEqual([run.turns[0].state for run in (direct, memory)], ["local", "local"])
        self.assertEqual(memory.turns[0].hint_sources, [])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_revocation_after_dispatch_stops_display_without_retry(self):
        def revoke(prompt):
            self.grant(self.hint_meeting, False)
            return self.reply(prompt)

        self.fixture.model.on_call = revoke
        _, memory = self.replay(self.question())
        self.assertEqual((memory.turns[0].state, memory.turns[0].requests), ("failed", 1))
        self.assertEqual((memory.turns[0].answer, memory.turns[0].cited_sources), (None, []))
        self.assertEqual((memory.turns[0].hint_sources, memory.turns[0].prompt_sources), (["hint"], ["archive"]))
        self.assertEqual(len(self.fixture.model.payloads), 1)

    def test_approval_remains_a_measured_outcome_and_sends_nothing(self):
        self.grant(self.archive_meeting, False)
        ask = self.question(kind="single", prompt="aqueduct？", hints=False, scope=self.archive_meeting)
        runs = self.replay(ask)
        self.assertEqual([run.turns[0].state for run in runs], ["approve", "approve"])
        self.assertTrue(all(run.turns[0].requests == 0 and not run.turns[0].prompt_sources for run in runs))
        self.assertEqual(self.fixture.model.payloads, [])

    def test_same_title_selection_is_measured_without_silently_picking_a_meeting(self):
        ask = self.question(kind="cross_meeting", prompt="《合成会议》里怎么定的？", hints=False)
        ask.archive_sources.append(self.hint_source.id)
        runs = self.replay(ask)
        self.assertEqual([run.turns[0].state for run in runs], ["choose", "choose"])
        self.assertEqual(self.fixture.model.payloads, [])

    def test_correction_after_dispatch_invalidates_the_old_archive_evidence(self):
        def correct(prompt):
            with self.wb.store.transaction() as db:
                meeting = self.wb.store._get(db, "wb_meeting", self.archive_meeting)
                segment, = final_segments(self.wb, db, meeting)
            self.wb.correct_transcript(self.owner, self.archive_meeting, segment["segment_id"],
                                       TranscriptCorrection(expected_revision=segment["revision"],
                                                            text="aqueduct 暂未确定登记人。"))
            return self.reply(prompt)

        self.fixture.model.on_call = correct
        _, memory = self.replay(self.question())
        self.assertEqual((memory.turns[0].state, memory.turns[0].requests), ("failed", 1))
        self.assertEqual((memory.turns[0].cited_sources, memory.turns[0].prompt_sources), ([], ["archive"]))
        self.assertEqual(len(self.fixture.model.payloads), 1)

    def test_bound_meeting_expands_evidence_for_both_arms_and_respects_request_limit(self):
        meeting = self.fixture.meeting([f"aqueduct handover-{index:02d}。" for index in range(16)])
        sources = [self.source(meeting, f"part-{i}", i) for i in range(16)]
        question = self.question(kind="uncertainty", prompt="aqueduct？", hints=False, scope=meeting)
        question = question.model_copy(update={"meeting_entry": True, "archive_sources": [s.id for s in sources],
                                               "evidence": []})
        missing = {"status": "missing", "short_answer": "目前材料不足。", "gap": "没有记录负责人。"}
        self.fixture.model.on_call = lambda prompt: missing
        dataset = self.dataset(question, sources=sources)
        archive, memory = replay_ask_pair(self.wb, self.owner, dataset)
        self.assertEqual([run.turns[0].requests for run in (archive, memory)], [2, 2])
        self.assertEqual([len(run.turns[0].prompt_sources) for run in (archive, memory)], [16, 16])
        self.assertEqual([run.turns[0].uncertainty for run in (archive, memory)], [["没有记录负责人。"]] * 2)
        packet, _ = evaluation.build_ask_packet(dataset, [archive, memory], "synthetic-test")
        self.assertTrue(all(version["uncertainty"] == ["没有记录负责人。"]
                            for version in packet["turns"][0]["versions"]))
        self.assertEqual(len(self.fixture.model.payloads), 4)
        self.fixture.model.payloads.clear()
        limited = dataset.model_copy(update={"max_requests": 1})
        runs = replay_ask_pair(self.wb, self.owner, limited)
        self.assertEqual([(run.turns[0].state, run.turns[0].requests) for run in runs],
                         [("failed", 1), ("failed", 1)])
        self.assertEqual(len(self.fixture.model.payloads), 2)
