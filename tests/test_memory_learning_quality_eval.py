import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from time import time

from tools.evaluate_memory_learning_quality import (
    AskAuthorization,
    AskDataset,
    AskGrant,
    AskJudgment,
    AskQuestion,
    AskReview,
    AskRun,
    AskTurnResult,
    Authorization,
    EntryJudgment,
    Expectation,
    Grant,
    PacketKey,
    ask_run_fingerprint,
    available_sources,
    build_ask_packet,
    build_packet,
    fingerprint,
    main,
    preflight,
    preflight_ask,
    record_hash,
    run_fingerprint,
    score,
    score_ask,
    synthetic_example,
)


def authorization_for(dataset):
    grants = []
    for source in dataset.sources:
        for purpose, recipient in (("local_review", None), ("extract", dataset.settings.extraction),
                                   ("answer", dataset.settings.answering)):
            grants.append(Grant(source=source.id, digest=source.digest, purpose=purpose, recipient=recipient))
    return Authorization(purpose="memory_learning_quality", dataset=record_hash(dataset),
                         expires_at=int(time()) + 1000, grants=grants)


class MemoryLearningQualityEvalTest(unittest.TestCase):
    def setUp(self):
        self.dataset, self.runs, self.key, self.review = synthetic_example()

    def replace_dataset(self, *, sources=None, cases=None):
        if sources is not None:
            self.dataset.sources = sources
        if cases is not None:
            self.dataset.cases = cases
        for run in self.runs:
            run.freeze = record_hash(self.dataset)

    def reseal_review(self):
        packet, mapping = build_packet(self.dataset, self.runs, self.key.seed)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(self.runs)
        self.review.judgments = [grade for grade in self.review.judgments if grade.blind_id in mapping]
        return {mapping[grade.blind_id][1]: grade for grade in self.review.judgments
                if mapping[grade.blind_id][2].id == "approval"}

    def test_recall_counts_targets_and_precision_counts_distinct_useful_entries(self):
        case = self.dataset.cases[0]
        case.expectations.append(Expectation(id="checklist", kind="verification_method",
                                             judgment="用验收清单。", evidence=["confirm"]))
        self.replace_dataset()
        for run in self.runs[1:]:
            entries = run.cases[0].entries
            entries[0].core = "验收资料先用验收清单校验版本，再归档。"
            entries.extend(entries[0].model_copy(update={"id": str(i), "core": content, "details": []})
                           for i, content in enumerate(("归档包须留正式版本。", "归档包须留正式版本。",
                                                         "今天已上传。"), 2))
        grades = self.reseal_review()
        for variant in ("concise", "detailed"):
            grades[variant].entries = [
                EntryJudgment(id="entry-1", expectations=["order", "checklist"], outcome="correct",
                              complete_evidence=True, issues=[]),
                EntryJudgment(id="entry-2", outcome="duplicate", duplicate_of="entry-3",
                              complete_evidence=True, issues=[]),
                EntryJudgment(id="entry-3", outcome="bonus_useful", complete_evidence=True, issues=[]),
                EntryJudgment(id="entry-4", outcome="irrelevant", complete_evidence=True, issues=["low_value"]),
            ]
        variant = score(self.dataset, self.runs, self.key, self.review)["variants"]["concise"]
        self.assertEqual(variant["target_recall"], {"numerator": 2, "denominator": 2, "fraction": 1.0})
        self.assertEqual(variant["output_precision"], {"numerator": 2, "denominator": 4, "fraction": 0.5})
        self.assertEqual(variant["bonus_useful_grounded"], 1)
        self.assertEqual(variant["duplicate_entries"], 1)

    def test_bonus_requires_complete_evidence_and_has_no_frozen_target_or_errors(self):
        grades = self.reseal_review()
        grade = grades["concise"].entries[0]
        grade.outcome = "bonus_useful"
        with self.assertRaisesRegex(ValueError, "invalid bonus useful entry"):
            score(self.dataset, self.runs, self.key, self.review)
        grade.expectation = None
        for changes in ({"complete_evidence": False}, {"issues": ["wrong_subject"]}, {"issues": ["low_value"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                grades["concise"].entries[0] = grade.model_copy(update=changes)
                score(self.dataset, self.runs, self.key, self.review)

    def test_target_recall_requires_each_frozen_targets_evidence(self):
        source = self.dataset.sources[0].model_copy(update={"id": "additional", "locator": "segment_2"})
        case = self.dataset.cases[0]
        case.sources.append(source.id)
        case.expectations.append(Expectation(id="checklist", kind="verification_method",
                                             judgment="用验收清单。", evidence=[source.id]))
        self.replace_dataset(sources=[*self.dataset.sources, source])
        grades = self.reseal_review()
        grades["concise"].entries[0] = EntryJudgment(
            id="entry-1", expectations=["order", "checklist"], outcome="correct", complete_evidence=True, issues=[],
        )
        with self.assertRaisesRegex(ValueError, "missing frozen target evidence"):
            score(self.dataset, self.runs, self.key, self.review)

    def test_incomplete_scores_keep_frozen_targets_and_observed_cost(self):
        self.runs[1].cases[0].status = "failed"
        self.runs[1].cases[0].entries.clear()
        self.runs[1].cases[0].answers.clear()
        grades = self.reseal_review()
        self.review.judgments.remove(grades["baseline"])
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertEqual(report["comparison_status"], "incomplete")
        self.assertEqual(report["variants"]["concise"]["target_recall"],
                         {"numerator": 0, "denominator": 1, "fraction": 0.0})
        self.assertEqual(report["variants"]["baseline"]["output_precision"],
                         {"numerator": 0, "denominator": 1, "fraction": 0.0})
        self.assertEqual(report["variants"]["concise"]["requests"], 5)
        self.assertEqual(report["variants"]["concise"]["average_requests_per_case"], 2.5)
        self.assertEqual(report["variants"]["concise"]["input_bytes"], 1900)
        case = next(row for row in report["case_results"] if row["case"] == "case-1" and row["variant"] == "concise")
        self.assertEqual(case["status"], "failed")
        self.assertEqual(case["metrics"]["requests"], 3)

    def test_holdout_gate_accepts_useful_extras_and_rejects_noise(self):
        seed_case = self.dataset.cases[0]
        seed_source = self.dataset.sources[0]
        sources, cases = [], []
        for group in range(5):
            source = seed_source.model_copy(update={"id": f"source-{group}", "meeting": f"meeting-{group}",
                                                    "recording": fingerprint(group)})
            sources.append(source)
            case = seed_case.model_copy(deep=True, update={"id": f"meeting-{group}", "meeting": source.meeting,
                                                          "sources": [source.id]})
            case.expectations = [Expectation(id=key, kind=kind, judgment=text, evidence=[source.id])
                                 for key, kind, text in (
                                     ("order", "decision", "先校验版本，再归档。"),
                                     ("label", "term", "归档包指最终交付文档。"),
                                     ("checklist", "verification_method", "用验收清单校验。"),
                                     ("upload", "discard", "本场进度是已上传。"),
                                 )]
            for question in case.questions:
                question.evidence = [source.id]
            cases.append(case)
        self.dataset.scope = "real"
        self.dataset.minimum_holdout_meetings = 5
        self.dataset.minimum_expectations = {"decision": 5, "term": 5, "verification_method": 5, "discard": 5}
        self.dataset.minimum_questions = {"core": 5, "follow_up": 5, "uncertainty": 1}
        cases[0].questions.append(self.dataset.cases[1].questions[0].model_copy(deep=True))
        self.replace_dataset(sources=sources, cases=cases)
        for run in self.runs:
            seed_result = run.cases[0]
            template = seed_result.entries[0]
            run.cases = []
            for case in cases:
                source_id = case.sources[0]
                entries = []
                if run.variant != "baseline":
                    for ordinal, text in enumerate(("先校验版本，再归档。", "归档包指最终交付文档。", "用验收清单校验。",
                                                    "汇报模板保留问题编号。", "备份需加盖工作组公章。"), 1):
                        entries.append(template.model_copy(update={"id": f"claim-{ordinal}", "core": text,
                                                                    "sources": [source_id], "details": []}))
                answers = [seed_result.answers[0].model_copy(update={"question": question.id,
                                                                     "text": question.expected,
                                                                     "cited_sources": question.evidence,
                                                                     "prompt_sources": [source_id], "entries": []})
                           for question in case.questions]
                run.cases.append(seed_result.model_copy(update={"case": case.id, "entries": entries,
                                                               "answers": answers, "extraction_sources": [source_id]}))
        authorization = authorization_for(self.dataset)
        packet, mapping = build_packet(self.dataset, self.runs, self.key.seed, authorization)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(self.runs)
        template_grade = self.review.judgments[0]
        self.review.judgments = [template_grade.model_copy(update={
            "blind_id": blind_id,
            "entries": [] if variant == "baseline" else [
                EntryJudgment(id=f"entry-{ordinal}", expectation=target, outcome="correct" if target else "bonus_useful",
                              complete_evidence=True, issues=[])
                for ordinal, target in enumerate(("order", "label", "checklist", None, None), 1)
            ],
            "answers": [template_grade.answers[0].model_copy(update={"question": question.id, "correct": True,
                                                                     "complete_evidence": True, "issues": []})
                        for question in case.questions],
        }) for blind_id, (_, variant, case, _) in mapping.items()]
        report = score(self.dataset, self.runs, self.key, self.review, authorization)
        self.assertTrue(report["selectable"])
        self.assertEqual(report["variants"]["concise"]["target_recall"]["fraction"], 1.0)
        self.assertEqual(report["variants"]["concise"]["output_precision"]["fraction"], 1.0)
        for grade in self.review.judgments:
            for entry in grade.entries[3:]:
                entry.outcome = "irrelevant"
        report = score(self.dataset, self.runs, self.key, self.review, authorization)
        self.assertFalse(report["selectable"])
        self.assertEqual(report["variants"]["concise"]["output_precision"]["fraction"], 0.6)

    def test_demo_captures_critical_bad_baseline_and_successful_zero_entries(self):
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertEqual(report["real_semantic_status"], "not_run")
        self.assertTrue(report["concise_pass"])
        self.assertTrue(report["detailed_pass"])
        self.assertFalse(report["selectable"])
        self.assertEqual(report["variants"]["baseline"]["issue_counts"]["reversed_order"], 2)
        self.assertEqual(report["variants"]["detailed"]["reviewed_cases"], 2)
        empty = [row for row in report["case_results"] if row["case"] == "case-2"]
        self.assertEqual(len(empty), 3)
        self.assertTrue(all(row["metrics"]["entries"] == 0 and row["metrics"]["missed"] == 0 for row in empty))

    def test_no_meeting_or_recording_crosses_split(self):
        first, second = self.dataset.sources
        self.dataset.cases[0].split = "development"
        second.recording = first.recording
        with self.assertRaisesRegex(ValueError, "crosses development and holdout"):
            preflight(self.dataset)
        second.recording = None
        self.dataset.cases[1].sources.append(first.id)
        with self.assertRaisesRegex(ValueError, "crosses development and holdout"):
            preflight(self.dataset)

    def test_reimports_count_as_one_independent_holdout(self):
        self.dataset.sources[1].recording = self.dataset.sources[0].recording
        self.replace_dataset()
        packet, _ = build_packet(self.dataset, self.runs, self.key.seed)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(self.runs)
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertEqual(report["coverage"]["independent_holdout_meetings"], 1)
        self.assertEqual(report["comparison_status"], "incomplete")

    def test_real_preflight_requires_specific_version_recipient_purpose_and_expiry(self):
        self.dataset.scope = "real"
        approved = authorization_for(self.dataset)
        self.assertEqual(set(preflight(self.dataset, approved)), {"confirm", "progress"})
        with self.assertRaisesRegex(ValueError, "current real-data approval"):
            preflight(self.dataset)
        with self.assertRaisesRegex(ValueError, "current real-data approval"):
            preflight(self.dataset, approved, now=approved.expires_at)
        for changes in (
            {"digest": fingerprint("different private version")},
            {"recipient": self.dataset.settings.extraction.model_copy(update={"mode": "service"})},
            {"purpose": "local_review", "recipient": None},
        ):
            almost = approved.model_copy(deep=True)
            almost.grants[1] = almost.grants[1].model_copy(update=changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "source, purpose and recipient"):
                preflight(self.dataset, almost)

    def test_packet_is_blinded_reproducible_and_does_not_label_versions(self):
        packet, mapping = build_packet(self.dataset, self.runs, self.key.seed)
        again, _ = build_packet(self.dataset, list(reversed(self.runs)), self.key.seed)
        self.assertEqual(packet, again)
        reseeded, _ = build_packet(self.dataset, self.runs, fingerprint("random alternate seed"))
        self.assertNotEqual(packet, reseeded)
        self.assertEqual(len(mapping), 6)
        packet_json = json.dumps(packet)
        for secret in (*[run.variant for run in self.runs], self.key.seed, self.dataset.settings.extraction.identity):
            self.assertNotIn(secret, packet_json)

    def test_detailed_gain_requires_the_answer_to_use_detail_evidence(self):
        detailed = self.runs[2].cases[0]
        detailed.entries[0].details.clear()
        packet, _ = build_packet(self.dataset, self.runs, self.key.seed)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(self.runs)
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertFalse(report["detailed_pass"])
        self.assertEqual(report["detailed_comparison"]["case-1"]["follow_up_improvements_without_detail_evidence"], [2])

    def test_cited_answer_grade_needs_frozen_evidence(self):
        self.runs[2].cases[0].answers[1].cited_sources.clear()
        self.reseal_review()
        with self.assertRaisesRegex(ValueError, "invalid correct answer grade"):
            score(self.dataset, self.runs, self.key, self.review)

    def test_score_is_redacted_and_measurements_are_bound_to_frozen_versions(self):
        report = json.dumps(score(self.dataset, self.runs, self.key, self.review), ensure_ascii=False)
        for private in ("验收", "approval_example", "progress_example", "before_archive", self.key.seed,
                        self.dataset.settings.extraction.identity):
            self.assertNotIn(private, report)
        self.dataset.sources[0].digest = fingerprint("new transcript revision")
        with self.assertRaisesRegex(ValueError, "does not match the frozen"):
            build_packet(self.dataset, self.runs, self.key.seed)

    def test_review_binds_even_trace_fields_hidden_from_reviewer(self):
        self.runs[0].cases[0].elapsed_ms += 1
        with self.assertRaisesRegex(ValueError, "underlying run evidence changed"):
            score(self.dataset, self.runs, self.key, self.review)

    def test_cutoffs_exclude_future_and_retired_evidence_from_extraction_and_answering(self):
        old, other = self.dataset.sources
        old.retired_at = 12
        current = old.model_copy(update={"id": "confirmed_v2", "version": 2, "available_at": 12, "retired_at": None})
        case = self.dataset.cases[0]
        case.sources.append(current.id)
        case.expectations[0].evidence = [current.id]
        case.questions[0].as_of = 11
        case.questions[1].evidence = [current.id]
        self.replace_dataset(sources=[old, current, other])
        sources = preflight(self.dataset)
        self.assertEqual(available_sources(sources, case, 11), {old.id})
        self.assertEqual(available_sources(sources, case, 12), {current.id})
        with self.assertRaisesRegex(ValueError, "extraction uses future or stale sources"):
            build_packet(self.dataset, self.runs, self.key.seed)
        result = self.runs[0].cases[0]
        result.extraction_sources[:] = [current.id]
        result.entries[0].sources[:] = [current.id]
        with self.assertRaisesRegex(ValueError, "answer uses memory learned after its replay time"):
            build_packet(self.dataset, self.runs[:1], self.key.seed)

    def test_detailed_must_share_core_and_cannot_lose_a_previous_correct_answer(self):
        detailed = self.runs[2]
        detailed.cases[0].entries[0].core = "归档后校验即可。"
        with self.assertRaisesRegex(ValueError, "same core and evidence"):
            build_packet(self.dataset, self.runs, self.key.seed)
        detailed.cases[0].entries[0].core = self.runs[1].cases[0].entries[0].core
        _, mapping = build_packet(self.dataset, self.runs, self.key.seed)
        for judgment in self.review.judgments:
            _, variant, case, _ = mapping[judgment.blind_id]
            if variant == "detailed" and case.id == "approval":
                judgment.answers[0].correct = False
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertTrue(report["concise_pass"])
        self.assertFalse(report["detailed_pass"])
        self.assertEqual(report["detailed_comparison"]["case-1"]["answer_regressions"], [1])

    def test_critical_concise_error_blocks_selection(self):
        _, mapping = build_packet(self.dataset, self.runs, self.key.seed)
        for judgment in self.review.judgments:
            _, variant, case, _ = mapping[judgment.blind_id]
            if variant == "concise" and case.id == "approval":
                judgment.entries[0].outcome = "wrong"
                judgment.entries[0].complete_evidence = False
                judgment.entries[0].issues = ["exception_as_rule"]
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertFalse(report["concise_pass"])
        self.assertFalse(report["detailed_pass"])

    def test_absent_and_unreviewed_versions_stay_incomplete(self):
        runs = self.runs[:2]
        packet, mapping = build_packet(self.dataset, runs, self.key.seed)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(runs)
        self.review.judgments = [item for item in self.review.judgments if item.blind_id in mapping]
        report = score(self.dataset, runs, self.key, self.review)
        self.assertEqual(report["comparison_status"], "incomplete")
        self.assertEqual(report["variants"]["detailed"]["not_run_cases"], 2)
        report = score(self.dataset, runs, self.key, self.review.model_copy(update={"judgments": []}))
        self.assertEqual(report["variants"]["baseline"]["reviewed_cases"], 0)
        self.assertEqual(report["variants"]["baseline"]["not_run_cases"], 0)

    def test_unfinished_case_stays_in_the_frozen_coverage_denominator(self):
        for run in self.runs:
            run.cases[1].status = "failed"
            run.cases[1].answers.clear()
        packet, mapping = build_packet(self.dataset, self.runs, self.key.seed)
        self.key.packet = self.review.packet = fingerprint(packet)
        self.key.runs = run_fingerprint(self.runs)
        self.review.judgments = [row for row in self.review.judgments if row.blind_id in mapping]
        report = score(self.dataset, self.runs, self.key, self.review)
        self.assertEqual(report["comparison_status"], "incomplete")
        self.assertEqual(report["variants"]["concise"]["failed_cases"], 1)

    def test_cli_requires_real_permissions_before_opening_run_files(self):
        self.dataset.scope = "real"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "private_data.json"
            data.write_text(self.dataset.model_dump_json())
            data.chmod(0o644)
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                code = main(["freeze", "--dataset", str(data), "--private-dir", directory,
                             "--output", str(root / "freeze.json")])
            self.assertEqual(code, 2)
            self.assertIn("accessible only to their owner", errors.getvalue())
            data.chmod(0o600)
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                code = main(["packet", "--dataset", str(data), "--private-dir", directory,
                             "--frozen", str(root / "not_present"), "--runs", str(root / "never_opened"),
                             "--packet", str(root / "packet"), "--key", str(root / "key")])
            self.assertEqual(code, 2)
            self.assertIn("current real-data approval", errors.getvalue())
            self.assertNotIn(directory, errors.getvalue())
            self.assertEqual(list(root.iterdir()), [data])

    def test_cli_freeze_packet_and_score_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def path(name):
                return str(root / f"{name}.json")

            for name, data in [("dataset", self.dataset), *[(run.variant, run) for run in self.runs]]:
                Path(path(name)).write_text(data.model_dump_json())
            initial = ["--dataset", path("dataset")]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["freeze", *initial, "--output", path("frozen")]), 0)
                common = [*initial, "--frozen", path("frozen"), "--key", path("key"),
                          "--runs", *[path(run.variant) for run in self.runs]]
                self.assertEqual(main(["packet", *common, "--packet", path("packet")]), 0)
                key = json.loads(Path(path("key")).read_text())
                self.assertEqual(Path(path("packet")).stat().st_mode & 0o777, 0o600)
                _, old_mapping = build_packet(self.dataset, self.runs, self.key.seed)
                _, mapping = build_packet(self.dataset, self.runs, key["seed"])
                by_case_variant = {(case_key, variant): blind_id
                                   for blind_id, (case_key, variant, _, _) in mapping.items()}
                for judgment in self.review.judgments:
                    case_key, variant, _, _ = old_mapping[judgment.blind_id]
                    judgment.blind_id = by_case_variant[case_key, variant]
                self.review.packet = key["packet"]
                Path(path("review")).write_text(self.review.model_dump_json())
                self.assertEqual(main(["score", *common, "--review", path("review"), "--output", path("report")]), 0)
            report = json.loads(Path(path("report")).read_text())
            self.assertTrue(report["detailed_pass"])
            self.assertFalse(report["selectable"])


class MemoryRecallEvalTest(unittest.TestCase):
    def setUp(self):
        seed_dataset, _, _, _ = synthetic_example()
        source = seed_dataset.sources[0]
        kinds = ["single", "cross_meeting", "alias", "follow_up", "uncertainty"] * 4
        self.dataset = AskDataset(
            scope="real", recipient=seed_dataset.settings.answering,
            retrieval_config=fingerprint("shared request"), memory_revision=fingerprint("A"),
            max_requests=2, max_input_bytes=6000, max_extra_elapsed_ms=40, sources=[source],
            meeting_labels={source.meeting: fingerprint(["编号会议", "2026-11-29"])},
            questions=[
                AskQuestion(id=f"q{number}", session=f"s{number // 5}", kind=kind, as_of=10,
                            prompt="哪份私有材料？", expected="使用合成材料。",
                            archive_sources=[source.id], hint_sources=[source.id],
                            evidence=[] if kind == "uncertainty" else [source.id])
                for number, kind in enumerate(kinds)
            ],
        )
        self.auth = AskAuthorization(
            purpose="memory_ask_recall", dataset=record_hash(self.dataset), expires_at=int(time()) + 1000,
            grants=[AskGrant(source=source.id, digest=source.digest, purpose=purpose, recipient=recipient)
                    for purpose, recipient in (("local_review", None), ("ask_archive", self.dataset.recipient),
                                                ("ask_memory", self.dataset.recipient))],
        )
        turns = [AskTurnResult(id=q.id, state="answered", answer=q.expected, cited_sources=q.evidence,
                               prompt_sources=q.archive_sources, requests=1, input_bytes=500, elapsed_ms=12)
                 for q in self.dataset.questions]
        self.runs = [AskRun(arm=arm, freeze=record_hash(self.dataset),
                            turns=[turn.model_copy(deep=True) for turn in turns])
                     for arm in ("archive", "memory")]
        for ordinal in range(2):
            direct, assisted = (run.turns[ordinal] for run in self.runs)
            direct.state, direct.requests, direct.input_bytes = "local", 0, 0
            direct.cited_sources, direct.prompt_sources = [], []
            assisted.hint_sources = [source.id]

    def graded(self):
        seed = fingerprint("ask packet seed")
        packet, mapping = build_ask_packet(self.dataset, self.runs, seed, self.auth)
        key = PacketKey(seed=seed, packet=fingerprint(packet), runs=ask_run_fingerprint(self.runs))
        grades = [
            AskJudgment(blind_id=blind_id, correct=turn.state == "answered" and (arm == "memory" or ordinal > 2),
                        complete_evidence=turn.state == "answered" and (arm == "memory" or ordinal > 2),
                        uncertainty_retained=True, issues=[])
            for blind_id, (ordinal, _, arm, turn) in mapping.items()
        ]
        return key, AskReview(packet=key.packet, judgments=grades)

    def test_gains_require_complete_blind_paired_results_and_cost_within_budget(self):
        report = score_ask(self.dataset, self.runs, *self.graded(), self.auth)
        self.assertTrue(report["selectable"])
        self.assertEqual(report["gains"], [1, 2])
        self.assertNotIn("私有材料", json.dumps(report, ensure_ascii=False))
        self.runs[1].turns[0].elapsed_ms += 41
        report = score_ask(self.dataset, self.runs, *self.graded(), self.auth)
        self.assertFalse(report["selectable"])
        self.assertEqual(report["over_latency_budget"], [1])
        self.runs[1].turns.pop()
        report = score_ask(self.dataset, self.runs, *self.graded(), self.auth)
        self.assertEqual(report["reviewed_pairs"], 19)
        self.assertEqual(report["comparison_status"], "incomplete")

    def test_same_archive_evidence_is_not_attributed_to_memory(self):
        direct, assisted = (run.turns[0] for run in self.runs)
        direct.prompt_sources = assisted.prompt_sources[:]
        direct.requests, direct.input_bytes = 1, 500
        report = score_ask(self.dataset, self.runs, *self.graded(), self.auth)
        self.assertEqual(report["gains"], [2])
        self.assertEqual(report["unattributed_improvements"], [1])
        self.assertFalse(report["selectable"])

    def test_uncertainty_loss_on_a_followup_blocks_ask(self):
        key, review = self.graded()
        _, mapping = build_ask_packet(self.dataset, self.runs, key.seed, self.auth)
        judgment = next(grade for grade in review.judgments if
                        mapping[grade.blind_id][1].kind == "follow_up" and mapping[grade.blind_id][2] == "memory")
        judgment.uncertainty_retained = False
        report = score_ask(self.dataset, self.runs, key, review, self.auth)
        self.assertFalse(report["selectable"])
        self.assertEqual(report["serious_or_uncertain"], [4])

    def test_rejects_missing_grants_and_hints_in_archive_only_arm(self):
        self.auth.grants.pop()
        with self.assertRaisesRegex(ValueError, "missing a source, purpose or recipient"):
            preflight_ask(self.dataset, self.auth)
        self.auth.grants.append(self.auth.grants[-1].model_copy(update={"purpose": "ask_memory"}))
        self.runs[0].turns[0].hint_sources = ["confirm"]
        with self.assertRaisesRegex(ValueError, "unavailable memory hints"):
            self.graded()

    def test_a_choice_is_scored_as_a_turn_and_can_count_as_regression(self):
        turn = self.runs[1].turns[-2]
        turn.state = "choose"
        turn.answer = None
        turn.cited_sources.clear()
        report = score_ask(self.dataset, self.runs, *self.graded(), self.auth)
        self.assertEqual(report["reviewed_pairs"], 20)
        self.assertEqual(report["regressions"], [19])
        self.assertFalse(report["selectable"])

    def test_answered_turn_needs_captured_cost_and_expected_citation(self):
        turn = self.runs[1].turns[0]
        turn.requests = 0
        turn.input_bytes = 0
        with self.assertRaisesRegex(ValueError, "missing request measurements"):
            self.graded()
        turn.requests = 1
        turn.input_bytes = 500
        turn.cited_sources.clear()
        with self.assertRaisesRegex(ValueError, "inconsistent Ask answer grade"):
            score_ask(self.dataset, self.runs, *self.graded(), self.auth)


if __name__ == "__main__":
    unittest.main()
