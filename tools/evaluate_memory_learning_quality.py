"""Build and score a blind comparison of Vera's meeting learning offline.

By default run the synthetic example. For a real comparison, use `schema`
for the JSON contracts, `freeze` before replay, then `packet` and `score`
with the frozen dataset and baseline/concise/detailed run exports. The
operator retains the packet key separately from the private reviewer packet.
Use source IDs, revisions and digests to find originals in the isolated
archive. Only the score and freeze reports are intended for sharing.

This tool reads supplied run exports. It never loads provider settings,
opens an archive, dispatches a model request, or grants a source permission.
The separate authorization file records approvals already obtained for the
actual recipients and source versions. Call preflight before an authorized
replay and use only available_sources at the case/question's replay time.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from time import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError


Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,96}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Variant = Literal["baseline", "concise", "detailed"]
ExpectationKind = Literal["term", "decision", "verification_method", "observation", "preference", "discard"]
QuestionKind = Literal["core", "follow_up", "uncertainty"]
Issue = Literal["proposal_as_decision", "exception_as_rule", "reversed_order", "wrong_subject",
                "wrong_negation", "missing_condition", "stale_decision", "unsupported",
                "low_value", "transcription_error", "missing_evidence", "other"]
VARIANTS = ("baseline", "concise", "detailed")
CORE_KINDS = {"term", "decision", "verification_method"}
CRITICAL = {"proposal_as_decision", "exception_as_rule", "reversed_order",
            "wrong_subject", "wrong_negation", "missing_condition", "stale_decision"}
INCOMPLETE_SUPPORT = CRITICAL | {"unsupported", "missing_evidence"}
NOT_USEFUL = INCOMPLETE_SUPPORT | {"low_value", "stale_decision", "transcription_error"}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Recipient(Record):
    mode: Literal["local_model", "service"]
    identity: Digest  # SHA-256 of the operator-verified recipient identity


class Settings(Record):
    extraction: Recipient
    answering: Recipient
    # Capture exact model settings, answer prompt, and shared input budget in
    # these fingerprints. Each run repeats the exact frozen settings.
    extraction_config: Digest
    answer_config: Digest
    answer_prompt: Digest
    max_requests: int = Field(ge=1)
    max_input_bytes: int = Field(ge=1)


class Source(Record):
    id: Identifier
    meeting: Identifier
    recording: Digest | None
    kind: Literal["transcript", "automatic_summary", "confirmed_revision", "verification"]
    locator: Identifier  # Stable item identity across its revisions
    version: int = Field(ge=1)
    digest: Digest
    available_at: int = Field(ge=0, description="Unix time the revision was available")
    retired_at: int | None = Field(default=None, ge=0, description="Exclusive end of availability")


class Expectation(Record):
    id: Identifier
    kind: ExpectationKind
    judgment: Text  # What the reviewer should expect, kept in the private packet
    evidence: list[Identifier] = Field(min_length=1)


class Question(Record):
    id: Identifier
    kind: QuestionKind
    prompt: Text
    expected: Text
    evidence: list[Identifier]
    as_of: int = Field(ge=0)
    expectation: Identifier | None = None


class Case(Record):
    id: Identifier
    meeting: Identifier
    split: Literal["development", "holdout"]
    as_of: int = Field(ge=0)
    sources: list[Identifier] = Field(min_length=1)
    expectations: list[Expectation] = Field(min_length=1)
    questions: list[Question] = Field(min_length=1)


class Dataset(Record):
    scope: Literal["synthetic", "real"]
    settings: Settings
    baseline_revision: Digest
    candidate_revision: Digest
    sources: list[Source] = Field(min_length=1)
    cases: list[Case] = Field(min_length=1)
    minimum_holdout_meetings: int = Field(ge=1)
    minimum_expectations: dict[ExpectationKind, Annotated[int, Field(ge=1)]] = Field(min_length=1)
    minimum_questions: dict[QuestionKind, Annotated[int, Field(ge=1)]] = Field(min_length=1)


class Grant(Record):
    source: Identifier
    digest: Digest
    purpose: Literal["local_review", "extract", "answer"]
    recipient: Recipient | None


class Authorization(Record):
    purpose: Literal["memory_learning_quality"]
    dataset: Digest
    expires_at: int = Field(ge=1)
    grants: list[Grant]


class Detail(Record):
    text: Text
    sources: list[Identifier] = Field(min_length=1)


class Entry(Record):
    id: Identifier
    candidate_revision: Digest
    core: Text
    sources: list[Identifier] = Field(min_length=1)
    details: list[Detail] = Field(default_factory=list)


class Answer(Record):
    question: Identifier
    text: Text
    cited_sources: list[Identifier]
    prompt_sources: list[Identifier]
    entries: list[Identifier]


class CaseRun(Record):
    case: Identifier
    status: Literal["completed", "failed", "not_run"]
    extraction_sources: list[Identifier]
    entries: list[Entry]
    answers: list[Answer]
    requests: int = Field(ge=0)
    input_bytes: int = Field(ge=0)
    elapsed_ms: int = Field(ge=0)


class Run(Record):
    variant: Variant
    algorithm_revision: Digest
    freeze: Digest
    settings: Settings
    cases: list[CaseRun]


class EntryJudgment(Record):
    id: Identifier
    expectation: Identifier | None = Field(default=None, description="Legacy single target; use expectations for new reviews")
    expectations: list[Identifier] = Field(default_factory=list, description="All frozen targets this entry covers")
    outcome: Literal["correct", "bonus_useful", "duplicate", "wrong", "irrelevant"] = Field(
        description="Use bonus_useful for a distinct reusable entry with full evidence outside the frozen targets",
    )
    duplicate_of: Identifier | None = Field(default=None, description="Blind ID of the distinct useful entry repeated here")
    complete_evidence: bool
    issues: list[Issue]
    note: Text | None = None  # Private rationale with exact evidence if needed


class AnswerJudgment(Record):
    question: Identifier
    correct: bool
    complete_evidence: bool
    issues: list[Issue]
    note: Text | None = None


class Judgment(Record):
    blind_id: Identifier
    entries: list[EntryJudgment]
    answers: list[AnswerJudgment]


class Review(Record):
    packet: Digest
    judgments: list[Judgment]


class PacketKey(Record):
    seed: Digest
    packet: Digest
    runs: Digest


AskArm = Literal["archive", "memory"]
AskScenario = Literal["single", "cross_meeting", "alias", "follow_up", "uncertainty"]
ASK_SCENARIOS = {"single", "cross_meeting", "alias", "follow_up", "uncertainty"}


class AskQuestion(Record):
    id: Identifier
    session: Identifier
    kind: AskScenario
    prompt: Text
    expected: Text
    as_of: int = Field(ge=0)
    scope: Identifier | None = None
    meeting_entry: bool = False
    archive_sources: list[Identifier]
    hint_sources: list[Identifier] = Field(default_factory=list)
    evidence: list[Identifier]


class AskDataset(Record):
    scope: Literal["synthetic", "real"]
    recipient: Recipient
    retrieval_config: Digest  # Shared model, prompt, retrieval and action policy.
    memory_revision: Digest
    max_requests: int = Field(ge=1)
    max_input_bytes: int = Field(ge=1)
    max_extra_elapsed_ms: int = Field(ge=0)
    sources: list[Source] = Field(min_length=1)
    questions: list[AskQuestion] = Field(min_length=1)
    meeting_labels: dict[Identifier, Digest] = Field(default_factory=dict)


class AskGrant(Record):
    source: Identifier
    digest: Digest
    purpose: Literal["local_review", "ask_archive", "ask_memory"]
    recipient: Recipient | None


class AskAuthorization(Record):
    purpose: Literal["memory_ask_recall"]
    dataset: Digest
    expires_at: int = Field(ge=1)
    grants: list[AskGrant]


class AskTurnResult(Record):
    id: Identifier
    state: Literal["answered", "local", "choose", "approve", "cancelled", "failed"]
    answer: Text | None = None
    uncertainty: list[Text] = Field(default_factory=list)
    cited_sources: list[Identifier]
    prompt_sources: list[Identifier]
    selected_meetings: list[Identifier] = Field(default_factory=list)
    hint_sources: list[Identifier] = Field(default_factory=list)
    requests: int = Field(ge=0)
    input_bytes: int = Field(ge=0)
    elapsed_ms: int = Field(ge=0)


class AskRun(Record):
    arm: AskArm
    freeze: Digest
    turns: list[AskTurnResult]


class AskJudgment(Record):
    blind_id: Identifier
    correct: bool
    complete_evidence: bool
    uncertainty_retained: bool
    issues: list[Issue]


class AskReview(Record):
    packet: Digest
    judgments: list[AskJudgment]


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def record_hash(record):
    return fingerprint(record.model_dump(mode="json"))


def run_fingerprint(runs):
    return fingerprint(sorted((run.variant, record_hash(run)) for run in runs))


def indexed(records, attr):
    result = {getattr(record, attr): record for record in records}
    if len(result) != len(records):
        raise ValueError("duplicate identifier")
    return result


def require(condition, error):
    if not condition:
        raise ValueError(error)


def available_sources(sources, case, as_of):
    return {source for source in case.sources if sources[source].available_at <= as_of
            and (sources[source].retired_at is None or as_of < sources[source].retired_at)}


def validate_dataset(dataset):
    sources = indexed(dataset.sources, "id")
    indexed(dataset.cases, "id")
    partitions = {}
    meetings = {}
    revisions = {}
    for source in dataset.sources:
        require(source.retired_at is None or source.available_at < source.retired_at,
                "invalid source availability interval")
        require(source.meeting not in meetings or meetings[source.meeting] == source.recording,
                "inconsistent recording identity within a meeting")
        meetings[source.meeting] = source.recording
        revisions.setdefault((source.meeting, source.kind, source.locator), []).append(source)
    for versions in revisions.values():
        versions.sort(key=lambda source: source.available_at)
        for older, newer in zip(versions, versions[1:]):
            require(older.retired_at is not None and older.retired_at <= newer.available_at
                    and older.version < newer.version, "overlapping or unordered source revisions")
    for case in dataset.cases:
        require(set(case.sources) <= sources.keys(), "unknown case source")
        expectations = indexed(case.expectations, "id")
        indexed(case.questions, "id")
        available = available_sources(sources, case, case.as_of)
        require(any(sources[key].meeting == case.meeting for key in available),
                "no source from the primary meeting available at case time")
        for source in (sources[key] for key in case.sources):
            groups = [("meeting", source.meeting)]
            if source.recording:
                groups.append(("recording", source.recording))
            for group in groups:
                require(partitions.setdefault(group, case.split) == case.split,
                        "meeting or same recording crosses development and holdout")
        for expectation in case.expectations:
            require(set(expectation.evidence) <= available, "expectation uses unavailable evidence")
        for question in case.questions:
            require(question.as_of <= case.as_of, "question is later than the case snapshot")
            require(question.kind == "uncertainty" or question.evidence, "answerable question needs evidence")
            require(set(question.evidence) <= available_sources(sources, case, question.as_of),
                    "question uses unavailable evidence")
            if question.kind == "follow_up":
                require(question.expectation in expectations and expectations[question.expectation].kind != "discard",
                        "follow-up must identify a reusable expectation")
    require({source for case in dataset.cases for source in case.sources} == sources.keys(),
            "dataset contains unreferenced source")
    return sources


def preflight(dataset, authorization=None, *, now=None, extraction_only=False):
    """Check the frozen manifest against independently approved grants before replay."""
    sources = validate_dataset(dataset)
    if dataset.scope == "synthetic":
        return sources
    if now is None:
        now = int(time())
    require(authorization is not None and authorization.dataset == record_hash(dataset)
            and now < authorization.expires_at, "current real-data approval is required")
    grants = {(grant.source, grant.digest, grant.purpose,
               record_hash(grant.recipient) if grant.recipient else None) for grant in authorization.grants}
    uses = [("local_review", None), ("extract", record_hash(dataset.settings.extraction))]
    if not extraction_only:
        uses.append(("answer", record_hash(dataset.settings.answering)))
    for source in sources.values():
        require(all((source.id, source.digest, purpose, recipient) in grants for purpose, recipient in uses),
                "real-data approval does not cover every source, purpose and recipient")
    return sources


def validate_run(dataset, sources, run):
    require(run.freeze == record_hash(dataset) and run.settings == dataset.settings,
            "run does not match the frozen input and shared settings")
    expected_revision = dataset.baseline_revision if run.variant == "baseline" else dataset.candidate_revision
    require(run.algorithm_revision == expected_revision, "run uses an unfrozen algorithm revision")
    by_case = indexed(run.cases, "case")
    cases = indexed(dataset.cases, "id")
    require(by_case.keys() <= cases.keys(), "unknown replay case")
    for result in run.cases:
        case = cases[result.case]
        require(result.requests <= dataset.settings.max_requests
                and result.input_bytes <= dataset.settings.max_input_bytes, "replay budget exceeded")
        used = set(result.extraction_sources)
        require(used <= available_sources(sources, case, case.as_of), "extraction uses future or stale sources")
        if result.status != "completed":
            require(not result.entries and not result.answers, "incomplete replay has final results")
            continue
        require(used, "completed replay has no processed sources")
        entries = indexed(result.entries, "id")
        questions = indexed(case.questions, "id")
        require(indexed(result.answers, "question").keys() == questions.keys(),
                "completed replay has missing or extra answers")
        for entry in result.entries:
            require(run.variant == "detailed" or not entry.details, "unexpected detailed content")
            require(set(entry.sources) <= used, "entry cites sources not processed in extraction")
            require(all(set(detail.sources) <= used for detail in entry.details), "detail cites unprocessed sources")
        for answer in result.answers:
            question = questions[answer.question]
            available = available_sources(sources, case, question.as_of)
            require(set(answer.entries) <= entries.keys(), "answer uses unknown entries")
            require(not answer.entries or used <= available,
                    "answer uses memory learned after its replay time; use a separate case snapshot")
            memory_sources = {source for key in answer.entries for source in entries[key].sources}
            for key in answer.entries:
                memory_sources.update(source for detail in entries[key].details for source in detail.sources)
            require(memory_sources | set(answer.prompt_sources) <= available, "answer uses future or stale sources")
            require(set(answer.cited_sources) <= memory_sources | set(answer.prompt_sources),
                    "answer cites sources outside its input")
    return by_case


def _review_entry(entry, label):
    text = ""
    citations = []
    for claim, sources in [(entry.core, entry.sources), *((item.text, item.sources) for item in entry.details)]:
        if text:
            text += "\n"
        start = len(text)
        text += claim
        citations.append({"start": start, "end": len(text), "sources": sources})
    return {"id": label, "text": text, "citations": citations}


def build_packet(dataset, runs, seed, authorization=None):
    sources = preflight(dataset, authorization)
    indexed(runs, "variant")
    by_variant = {run.variant: validate_run(dataset, sources, run) for run in runs}
    cases, mapping = [], {}
    for case_no, case in enumerate(dataset.cases, start=1):
        if case.split != "holdout":
            continue
        results = {
            variant: reports[case.id] for variant, reports in by_variant.items()
            if case.id in reports and reports[case.id].status == "completed"
        }
        direct_sources = [
            {answer.question: set(answer.prompt_sources) for answer in result.answers} for result in results.values()
        ]
        require(all(sources == direct_sources[0] for sources in direct_sources[1:]),
                "compared variants must receive the same direct answer sources")
        if "concise" in results and "detailed" in results:
            concise, detailed = results["concise"], results["detailed"]
            require({entry.id: entry for entry in concise.entries}
                    == {entry.id: entry.model_copy(update={"details": []}) for entry in detailed.entries},
                    "concise and detailed must share the same core and evidence")
            require(set(concise.extraction_sources) == set(detailed.extraction_sources),
                    "concise and detailed must share the same extraction sources")
        case_key = "case-" + str(case_no)
        versions = []
        for variant, result in results.items():
            blind_id = fingerprint([seed, case_key, variant])[:24]
            mapping[blind_id] = (case_key, variant, case, result)
            # Map model-/archive-provided IDs to ordinals. The reviewer receives
            # the core and additions together, with no variant or version label.
            entry_ids = {entry.id: "entry-" + str(i) for i, entry in enumerate(result.entries, 1)}
            versions.append({
                "blind_id": blind_id,
                "entries": [_review_entry(entry, entry_ids[entry.id]) for entry in result.entries],
                "answers": [{"question": answer.question, "text": answer.text, "sources": answer.cited_sources}
                            for answer in result.answers],
            })
        versions.sort(key=lambda version: version["blind_id"])
        cases.append({
            "case": case_key, "sources": [sources[key].model_dump(mode="json") for key in case.sources],
            "expectations": [item.model_dump(mode="json") for item in case.expectations],
            "questions": [item.model_dump(mode="json") for item in case.questions],
            "versions": versions,
        })
    return {"schema": 1, "freeze": record_hash(dataset), "cases": cases}, mapping


@dataclass
class Assessment:
    metrics: Counter
    correct: set
    grounded: set
    cited: set
    useful: set
    wrong: set
    answers: set
    entry_issues: dict
    answer_issues: dict
    issues: Counter


def _assess(case, result, judgment):
    expected = {item.id: item for item in case.expectations}
    needed = {item.id for item in case.expectations if item.kind != "discard"}
    entries = indexed(judgment.entries, "id")
    answer_grades = indexed(judgment.answers, "question")
    require(entries.keys() == {"entry-" + str(i) for i in range(1, len(result.entries) + 1)}
            and answer_grades.keys() == {item.id for item in case.questions}, "incomplete or extra review grades")
    correct, grounded, cited, useful, wrong = set(), set(), set(), set(), set()
    entry_issues, answer_issues = {}, {}
    issues = Counter()
    metrics = Counter(entries=len(entries), expectations=len(needed), questions=len(answer_grades))
    useful_labels, duplicate_labels, useful_content = set(), set(), set()
    for order, entry in enumerate(result.entries, 1):
        grade = entries[f"entry-{order}"]
        content = (" ".join(entry.core.casefold().split()),
                   frozenset(" ".join(detail.text.casefold().split()) for detail in entry.details))
        require(grade.expectation is None or not grade.expectations, "use one target field in a review grade")
        targets = [grade.expectation] if grade.expectation is not None else grade.expectations
        require(len(set(targets)) == len(targets) and set(targets) <= expected.keys(), "invalid targets in review")
        entry_problems = set(grade.issues)
        issues.update(entry_problems)
        if entry_problems:
            entry_issues[entry.id] = entry_problems
        require(not grade.complete_evidence or not INCOMPLETE_SUPPORT.intersection(entry_problems),
                "cited entry grade has incomplete support")
        require((grade.duplicate_of is not None) == (grade.outcome == "duplicate"), "invalid duplicate entry grade")
        if grade.outcome == "correct":
            require(targets and set(targets) <= needed and not CRITICAL.intersection(entry_problems),
                    "invalid correct entry grade")
            correct.update(targets)
            metrics["correct_entries"] += 1
            if grade.complete_evidence:
                sources = set(entry.sources)
                sources.update(source for detail in entry.details for source in detail.sources)
                require(all(set(expected[target].evidence) <= sources for target in targets),
                        "entry is missing frozen target evidence")
                if not NOT_USEFUL.intersection(entry_problems):
                    grounded.update(targets)
                    if content not in useful_content:
                        useful.add(entry.id)
                        metrics["useful_grounded"] += 1
                    else:
                        metrics["duplicate_entries"] += 1
                    useful_labels.add(grade.id)
                    useful_content.add(content)
        elif grade.outcome == "bonus_useful":
            require(not targets and grade.complete_evidence and not NOT_USEFUL.intersection(entry_problems),
                    "invalid bonus useful entry")
            if content not in useful_content:
                useful.add(entry.id)
                metrics["bonus_useful_grounded"] += 1
            else:
                metrics["duplicate_entries"] += 1
            useful_labels.add(grade.id)
            useful_content.add(content)
        elif grade.outcome == "wrong":
            wrong.add(entry.id)
            metrics["wrong_entries"] += 1
        elif grade.outcome == "duplicate":
            require(not targets and grade.duplicate_of != grade.id, "invalid duplicate entry grade")
            duplicate_labels.add(grade.duplicate_of)
            metrics["duplicate_entries"] += 1
        else:
            metrics["irrelevant_entries"] += 1
        if grade.complete_evidence:
            metrics["fully_cited_entries"] += 1
            cited.add(entry.id)
        metrics["input_text_chars"] += len(entry.core) + sum(len(detail.text) for detail in entry.details)
    require(duplicate_labels <= useful_labels, "duplicate must refer to a distinct useful entry in this version")
    answer_ok = set()
    questions = indexed(case.questions, "id")
    answers = indexed(result.answers, "question")
    for grade in answer_grades.values():
        issues.update(set(grade.issues))
        if grade.issues:
            answer_issues[grade.question] = set(grade.issues)
        if grade.correct and grade.complete_evidence:
            require(answers[grade.question].text.strip()
                    and set(questions[grade.question].evidence) <= set(answers[grade.question].cited_sources)
                    and not INCOMPLETE_SUPPORT.intersection(grade.issues), "invalid correct answer grade")
            answer_ok.add(grade.question)
    metrics.update(missed=len(needed - correct), correct_targets=len(correct), grounded_targets=len(grounded),
                   correct_answers=len(answer_ok),
                   requests=result.requests, input_bytes=result.input_bytes, elapsed_ms=result.elapsed_ms)
    return Assessment(metrics, correct, grounded, cited, useful, wrong, answer_ok, entry_issues, answer_issues, issues)


METRICS = ("entries", "expectations", "correct_entries", "wrong_entries", "irrelevant_entries",
           "fully_cited_entries", "missed", "useful_grounded", "bonus_useful_grounded", "duplicate_entries",
           "correct_targets", "grounded_targets", "questions", "correct_answers",
           "requests", "input_bytes", "elapsed_ms", "input_text_chars")


def _ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "fraction": numerator / denominator if denominator else None}


def _quality_rates(metrics):
    return {
        "target_recall": _ratio(metrics["grounded_targets"], metrics["expectations"]),
        "output_precision": _ratio(metrics["useful_grounded"] + metrics["bonus_useful_grounded"], metrics["entries"]),
    }


def _gate_counts(dataset):
    recordings = {source.meeting: source.recording for source in dataset.sources}
    holdout = [case for case in dataset.cases if case.split == "holdout"]
    # Reimports count as one independent sample, even when stored as separate meetings.
    groups = {("recording", recordings[case.meeting]) if recordings[case.meeting]
              else ("meeting", case.meeting) for case in holdout}
    expectations = Counter(item.kind for case in holdout for item in case.expectations)
    questions = Counter(item.kind for case in holdout for item in case.questions)
    required_expectations = CORE_KINDS | {"discard"}
    required_questions = {"core", "follow_up", "uncertainty"}
    sufficient = ((dataset.scope == "synthetic" or required_expectations <= dataset.minimum_expectations.keys()
                    and required_questions <= dataset.minimum_questions.keys())
                  and (dataset.scope != "real" or len(groups) >= 5
                         and all(expectations[kind] >= 5 for kind in required_expectations))
                  and len(groups) >= dataset.minimum_holdout_meetings
                  and all(expectations[kind] >= count for kind, count in dataset.minimum_expectations.items())
                  and all(questions[kind] >= count for kind, count in dataset.minimum_questions.items()))
    return {"independent_holdout_meetings": len(groups),
            "expectations": dict(expectations), "questions": dict(questions), "sufficient": sufficient}


def score(dataset, runs, key, review, authorization=None):
    packet, mapping = build_packet(dataset, runs, key.seed, authorization)
    require(key.packet == review.packet == fingerprint(packet) and key.runs == run_fingerprint(runs),
            "review packet or underlying run evidence changed")
    by_blind = indexed(review.judgments, "blind_id")
    require(by_blind.keys() <= mapping.keys(), "unknown blind review ID")
    report = {
        "schema": 1, "scope": dataset.scope, "freeze": record_hash(dataset), "coverage": _gate_counts(dataset),
        "real_semantic_status": "not_run" if dataset.scope == "synthetic" else "incomplete",
        "case_results": [], "variants": {}, "selectable": False,
    }
    counts = {name: Counter() for name in VARIANTS}
    issues_by_variant = {name: Counter() for name in VARIANTS}
    by_case = {}
    detailed_results = {}
    statuses = {name: Counter() for name in VARIANTS}
    attempted = Counter()
    for blind_id, (case_key, variant, case, result) in mapping.items():
        if blind_id in by_blind:
            assessment = _assess(case, result, by_blind[blind_id])
            issues_by_variant[variant].update(assessment.issues)
            by_case.setdefault(case_key, (case, {}))[1][variant] = assessment
            if variant == "detailed":
                detailed_results[case_key] = result
    holdout = [(f"case-{index}", case) for index, case in enumerate(dataset.cases, 1) if case.split == "holdout"]
    runs_by_variant = {run.variant: indexed(run.cases, "case") for run in runs}
    for case_key, case in holdout:
        assessments = by_case.get(case_key, (case, {}))[1]
        for variant in VARIANTS:
            result = runs_by_variant.get(variant, {}).get(case.id)
            assessment = assessments.get(variant)
            status = result.status if result else "not_run"
            statuses[variant][status] += 1
            if result and (status != "not_run" or result.requests or result.input_bytes or result.elapsed_ms):
                attempted[variant] += 1
            if assessment:
                metrics = assessment.metrics
            else:
                target_count = sum(item.kind != "discard" for item in case.expectations)
                metrics = Counter(expectations=target_count, missed=target_count, questions=len(case.questions))
                if result:
                    metrics.update(entries=len(result.entries), requests=result.requests,
                                   input_bytes=result.input_bytes, elapsed_ms=result.elapsed_ms)
            counts[variant].update(metrics)
            report["case_results"].append({
                "case": case_key, "variant": variant, "status": status, "reviewed": assessment is not None,
                "metrics": {name: metrics[name] for name in METRICS}, **_quality_rates(metrics),
                "issue_counts": dict(assessment.issues) if assessment else {},
            })
    report["case_results"].sort(key=lambda result: (result["case"], result["variant"]))
    for variant in VARIANTS:
        metrics = counts[variant]
        attempts = attempted[variant]
        report["variants"][variant] = {
            **{name: metrics[name] for name in METRICS}, **_quality_rates(metrics),
            "issue_counts": dict(issues_by_variant[variant]),
            "reviewed_cases": sum(variant in versions for _, versions in by_case.values()),
            "failed_cases": statuses[variant]["failed"],
            "not_run_cases": statuses[variant]["not_run"],
            "attempted_cases": attempts,
            "average_requests_per_case": metrics["requests"] / attempts if attempts else None,
            "average_input_bytes_per_case": metrics["input_bytes"] / attempts if attempts else None,
            "useful_grounded_fraction": _ratio(metrics["useful_grounded"], metrics["entries"])["fraction"],
        }
    report["grounded_coverage"] = {}
    for variant in VARIANTS:
        grounded = Counter()
        for case, variants in by_case.values():
            if variant in variants:
                grounded.update(item.kind for item in case.expectations if item.id in variants[variant].grounded)
        report["grounded_coverage"][variant] = {
            kind: {"grounded": grounded[kind], "expected": expected}
            for kind, expected in sorted(report["coverage"]["expectations"].items()) if kind != "discard"
        }
    if (not holdout or len(by_blind) != len(VARIANTS) * len(holdout)
            or not report["coverage"]["sufficient"]):
        report["comparison_status"] = "incomplete"
        return report

    def rate(variant, numerator, denominator):
        return Fraction(counts[variant][numerator], counts[variant][denominator] or 1)

    def precision(variant):
        metrics = counts[variant]
        return Fraction(metrics["useful_grounded"] + metrics["bonus_useful_grounded"], metrics["entries"] or 1)

    concise_pass = (
        not CRITICAL.intersection(issues_by_variant["concise"])
        and rate("concise", "correct_targets", "expectations") >= rate("baseline", "correct_targets", "expectations")
        and rate("concise", "fully_cited_entries", "entries") >= rate("baseline", "fully_cited_entries", "entries")
        and precision("concise") >= precision("baseline")
        and counts["concise"]["grounded_targets"] > counts["baseline"]["grounded_targets"]
    )
    if dataset.scope == "real":
        core = report["grounded_coverage"]["concise"]
        baseline = report["grounded_coverage"]["baseline"]
        concise_pass = (concise_pass
                        and rate("concise", "grounded_targets", "expectations") >= Fraction(7, 10)
                        and precision("concise") >= Fraction(9, 10)
                        and all(Fraction(core[kind]["grounded"], core[kind]["expected"]) >= Fraction(3, 5)
                                and core[kind]["grounded"] >= baseline[kind]["grounded"] for kind in CORE_KINDS))
    comparisons = {}
    follow_up_gains, follow_up_cases = Counter(), Counter()
    for case_key, (case, versions) in sorted(by_case.items()):
        concise, detailed = versions["concise"], versions["detailed"]
        result = detailed_results[case_key]
        answers = indexed(result.answers, "question")
        detail_sources = {entry.id: {source for detail in entry.details for source in detail.sources}
                          for entry in result.entries}
        improved = [item for item in case.questions if item.kind == "follow_up"
                    and item.id in detailed.answers - concise.answers]
        new = [item for item in improved if any(
            set(answers[item.id].cited_sources) & detail_sources[entry_id]
            for entry_id in answers[item.id].entries)]
        expectations = indexed(case.expectations, "id")
        follow_up_gains.update(expectations[item.expectation].kind for item in new)
        follow_up_cases.update(expectations[item.expectation].kind
                               for item in case.questions if item.kind == "follow_up")
        new_errors = bool(detailed.wrong - concise.wrong) or any(
            problems - previous.get(item, set())
            for previous, current in ((concise.entry_issues, detailed.entry_issues),
                                      (concise.answer_issues, detailed.answer_issues))
            for item, problems in current.items())
        comparisons[case_key] = {
            "new_follow_up_correct": [index for index, item in enumerate(case.questions, 1)
                                      if item in new],
            "follow_up_improvements_without_detail_evidence": [
                index for index, item in enumerate(case.questions, 1) if item in improved and item not in new],
            "answer_regressions": [index for index, item in enumerate(case.questions, 1)
                                   if item.id in concise.answers - detailed.answers],
            "core_or_evidence_regressed": not (concise.correct <= detailed.correct
                                               and concise.grounded <= detailed.grounded
                                               and concise.cited <= detailed.cited
                                               and concise.useful <= detailed.useful),
            "new_errors": bool(new_errors),
        }
    detailed_kinds = {kind for kind in follow_up_gains
                      if dataset.scope == "synthetic" or follow_up_cases[kind] >= 5}
    detailed_pass = (concise_pass and not CRITICAL.intersection(issues_by_variant["detailed"])
                     and all(not (row["answer_regressions"] or row["core_or_evidence_regressed"] or row["new_errors"])
                             for row in comparisons.values())
                     and bool(detailed_kinds))
    report.update(comparison_status="scored", concise_pass=concise_pass, detailed_pass=detailed_pass,
                  detailed_comparison=comparisons, additional_usage={
                      variant: {metric: counts[variant][metric] - counts["baseline"][metric]
                                for metric in ("requests", "input_bytes", "elapsed_ms")}
                      for variant in ("concise", "detailed")
                  })
    if dataset.scope == "real":
        report["real_semantic_status"] = "passed" if concise_pass else "failed"
        report["selectable"] = concise_pass
        if concise_pass:
            report["selected_by_type"] = {
                kind: "detailed" if detailed_pass and kind in detailed_kinds else "concise"
                for kind in report["coverage"]["expectations"] if kind != "discard"
            }
    return report


def preflight_ask(dataset, authorization=None, *, now=None):
    sources = indexed(dataset.sources, "id")
    indexed(dataset.questions, "id")
    sessions = {}
    uses = set()
    archive_meetings = set()
    for question in dataset.questions:
        previous = sessions.get(question.session)
        if previous:
            require(previous.as_of <= question.as_of, "unordered conversation time")
        require(question.kind != "follow_up" or previous, "follow-up without initial question")
        require(not question.meeting_entry or previous is None and question.scope is not None,
                "meeting entry requires an initial scoped question")
        sessions[question.session] = question
        if question.scope is not None:
            archive_meetings.add(question.scope)
        archive = set(question.archive_sources)
        hints = set(question.hint_sources)
        require(archive | hints <= sources.keys(), "unknown Ask source")
        require(set(question.evidence) <= archive and (question.evidence or question.kind == "uncertainty"),
                "invalid expected Ask evidence")
        for key in archive | hints:
            source = sources[key]
            require(source.available_at <= question.as_of
                    and (source.retired_at is None or question.as_of < source.retired_at),
                    "Ask freeze includes future or retired material")
            require(question.scope is None or source.meeting == question.scope,
                    "Ask freeze crosses the selected meeting")
            if key in archive:
                require(source.kind == "transcript", "Ask answer evidence must be a transcript")
                archive_meetings.add(source.meeting)
                uses.add((key, source.digest, "ask_archive", record_hash(dataset.recipient)))
            if key in hints:
                uses.add((key, source.digest, "ask_memory", record_hash(dataset.recipient)))
            uses.add((key, source.digest, "local_review", None))
    if dataset.scope == "real":
        require(archive_meetings == dataset.meeting_labels.keys(),
                "real Ask replay needs approved redacted meeting titles and dates")
        if now is None:
            now = int(time())
        require(authorization is not None and authorization.dataset == record_hash(dataset)
                and now < authorization.expires_at, "current Ask replay approval is required")
        grants = {(grant.source, grant.digest, grant.purpose,
                   record_hash(grant.recipient) if grant.recipient else None) for grant in authorization.grants}
        require(uses <= grants, "Ask approval is missing a source, purpose or recipient")
    return sources


def ask_run_fingerprint(runs):
    return fingerprint(sorted((run.arm, record_hash(run)) for run in runs))


def build_ask_packet(dataset, runs, seed, authorization=None):
    sources = preflight_ask(dataset, authorization)
    arms = indexed(runs, "arm")
    questions = indexed(dataset.questions, "id")
    by_arm = {}
    for arm, run in arms.items():
        require(run.freeze == record_hash(dataset), "Ask run does not match the freeze")
        by_id = indexed(run.turns, "id")
        require(list(by_id) == [key for key in questions if key in by_id], "unknown or unordered Ask turns")
        for key, turn in by_id.items():
            question = questions[key]
            require(set(turn.prompt_sources) <= set(question.archive_sources)
                    and set(turn.cited_sources) <= set(question.archive_sources),
                    "Ask turn uses unavailable archive evidence")
            allowed_meetings = {sources[source].meeting for source in question.archive_sources} | {question.scope}
            require(set(turn.selected_meetings) <= allowed_meetings, "Ask turn selected an unavailable meeting")
            require(turn.state != "answered" or turn.answer and set(turn.cited_sources) <= set(turn.prompt_sources),
                    "Ask answer cites sources outside its prompt")
            require((turn.requests == 0) == (turn.input_bytes == 0)
                    and (turn.state != "answered" or turn.requests > 0),
                    "Ask turn is missing request measurements")
            allowed_hints = question.hint_sources if arm == "memory" else ()
            require(set(turn.hint_sources) <= set(allowed_hints), "Ask turn uses unavailable memory hints")
            require(turn.requests <= dataset.max_requests and turn.input_bytes <= dataset.max_input_bytes,
                    "Ask replay budget exceeded")
        by_arm[arm] = by_id
    packet, mapping = [], {}
    for ordinal, question in enumerate(dataset.questions, 1):
        versions = []
        for arm, turns in by_arm.items():
            if question.id in turns:
                turn = turns[question.id]
                blind_id = fingerprint([seed, "ask", ordinal, arm])[:24]
                versions.append({"blind_id": blind_id, "state": turn.state, "answer": turn.answer,
                                 "uncertainty": turn.uncertainty,
                                 "cited_sources": turn.cited_sources})
                mapping[blind_id] = ordinal, question, arm, turn
        packet.append({"turn": ordinal, "prompt": question.prompt, "expected": question.expected,
                       "evidence": question.evidence, "versions": sorted(versions, key=lambda value: value["blind_id"])})
    return {"schema": 1, "freeze": record_hash(dataset), "turns": packet}, mapping


def score_ask(dataset, runs, key, review, authorization=None):
    packet, mapping = build_ask_packet(dataset, runs, key.seed, authorization)
    require(key.packet == review.packet == fingerprint(packet) and key.runs == ask_run_fingerprint(runs),
            "Ask review packet or underlying run evidence changed")
    grades = indexed(review.judgments, "blind_id")
    require(grades.keys() <= mapping.keys(), "unknown Ask blind review ID")
    turns = {}
    for blind_id, grade in grades.items():
        ordinal, question, arm, result = mapping[blind_id]
        require(not (grade.correct and grade.complete_evidence) or result.state in {"answered", "local"}
                and result.answer and set(question.evidence) <= set(result.cited_sources)
                and not (CRITICAL | {"unsupported", "missing_evidence"}).intersection(grade.issues),
                "inconsistent Ask answer grade")
        grounded = grade.correct and grade.complete_evidence
        turns.setdefault(ordinal, {})[arm] = {
            "state": result.state, "grounded": grounded,
            "kind": question.kind,
            "missed_evidence": not set(question.evidence) <= set(result.prompt_sources) | set(result.cited_sources),
            "uncertainty_lost": not grade.uncertainty_retained,
            "severe_error": bool((CRITICAL | {"unsupported", "stale_decision"}).intersection(grade.issues)),
            "requests": result.requests, "input_bytes": result.input_bytes, "elapsed_ms": result.elapsed_ms,
            "used_memory_hint": bool(result.hint_sources),
        }
    pairs = {key: value for key, value in turns.items() if len(value) == 2}
    traces = {(ordinal, arm): result for ordinal, _, arm, result in mapping.values()}
    for ordinal, pair in pairs.items():
        archive, memory = (traces[ordinal, arm] for arm in ("archive", "memory"))
        pair["memory"]["different_prompt_sources"] = set(memory.prompt_sources) != set(archive.prompt_sources)
        pair["memory"]["different_meetings"] = set(memory.selected_meetings) != set(archive.selected_meetings)
        target_evidence = set(dataset.questions[ordinal - 1].evidence)
        pair["memory"]["added_target_evidence"] = bool(
            target_evidence & (set(memory.prompt_sources) - set(archive.prompt_sources)))
    improved = [key for key, row in sorted(pairs.items())
                if row["memory"]["grounded"] and not row["archive"]["grounded"]]
    gains = [key for key in improved if pairs[key]["memory"]["used_memory_hint"]
             and pairs[key]["memory"]["added_target_evidence"]]
    regressions = [key for key, row in sorted(pairs.items()) if row["archive"]["grounded"] and not row["memory"]["grounded"]]
    invalid = [key for key, row in sorted(pairs.items()) if row["memory"]["severe_error"]
               or row["memory"]["uncertainty_lost"]]
    over_latency = [key for key, row in sorted(pairs.items())
                    if row["memory"]["elapsed_ms"] - row["archive"]["elapsed_ms"] > dataset.max_extra_elapsed_ms]
    coverage = Counter(question.kind for question in dataset.questions)
    complete = len(pairs) == len(dataset.questions) and all(
        result["state"] != "failed" for row in pairs.values() for result in row.values())
    sufficient = len(pairs) >= 20 and ASK_SCENARIOS <= coverage.keys()
    passed = complete and sufficient and len(gains) >= 2 and not (regressions or invalid or over_latency)
    return {
        "schema": 1, "scope": dataset.scope, "freeze": record_hash(dataset), "questions": len(dataset.questions),
        "reviewed_pairs": len(pairs), "coverage": dict(coverage), "gains": gains, "regressions": regressions,
        "unattributed_improvements": [key for key in improved if key not in gains],
        "serious_or_uncertain": invalid, "over_latency_budget": over_latency, "turns": turns,
        "comparison_status": "scored" if complete else "incomplete",
        "selectable": dataset.scope == "real" and passed,
    }


def synthetic_example():
    """Small deterministic example including a successful zero-entry meeting."""
    def digest(label):
        return fingerprint(["synthetic", label])
    recipient = Recipient(mode="local_model", identity=digest("model"))
    settings = Settings(extraction=recipient, answering=recipient,
                        extraction_config=digest("extract"), answer_config=digest("answer"),
                        answer_prompt=digest("prompt"), max_requests=4, max_input_bytes=5000)
    dataset = Dataset(
        scope="synthetic", settings=settings, baseline_revision=digest("baseline"), candidate_revision=digest("candidate"),
        sources=[
            Source(id="confirm", meeting="approval_example", recording=digest("first audio"), kind="transcript",
                   locator="segment_1", version=1, digest=digest("confirm"), available_at=10),
            Source(id="progress", meeting="progress_example", recording=None, kind="transcript",
                   locator="segment_1", version=1, digest=digest("progress"), available_at=10),
        ],
        cases=[
            Case(id="approval", meeting="approval_example", split="holdout", as_of=12, sources=["confirm"],
                 expectations=[Expectation(id="order", kind="decision", evidence=["confirm"],
                                           judgment="先校验版本，再归档；仅适用于验收资料。")],
                 questions=[
                     Question(id="before_archive", kind="core", prompt="归档前要做什么？", expected="校验版本。",
                              evidence=["confirm"], as_of=12),
                     Question(id="which_record", kind="follow_up", prompt="用哪份材料校验？",
                              expected="用验收清单。", evidence=["confirm"], as_of=12, expectation="order"),
                 ]),
            Case(id="progress_only", meeting="progress_example", split="holdout", as_of=12, sources=["progress"],
                 expectations=[Expectation(id="ignore", kind="discard", judgment="包已上传是本场进度。",
                                           evidence=["progress"])],
                 questions=[Question(id="no_rule", kind="uncertainty", prompt="有统一的上传规范吗？",
                                     expected="本场未确定统一规范。", evidence=[], as_of=12)]),
        ],
        minimum_holdout_meetings=2, minimum_expectations={"decision": 1, "discard": 1},
        minimum_questions={"core": 1, "follow_up": 1, "uncertainty": 1},
    )
    core = Entry(id="c-1", candidate_revision=digest("shared-candidate"), sources=["confirm"],
                 core="验收资料先校验版本，再归档。")
    variants = {
        "baseline": core.model_copy(update={"core": "归档完成后再校验版本。"}),
        "concise": core,
        "detailed": core.model_copy(update={"details": [Detail(text="用验收清单校验。", sources=["confirm"])]}),
    }
    runs = [Run(
        variant=variant, algorithm_revision=digest("baseline" if variant == "baseline" else "candidate"),
        freeze=record_hash(dataset), settings=settings,
        cases=[
            CaseRun(case="approval", status="completed", extraction_sources=["confirm"], entries=[entry],
                    answers=[
                        Answer(question="before_archive", text=entry.core, entries=[entry.id],
                               cited_sources=["confirm"], prompt_sources=[]),
                        Answer(question="which_record", text="用验收清单。" if entry.details else "材料未确定。",
                               entries=[entry.id], cited_sources=["confirm"] if entry.details else [], prompt_sources=[]),
                    ], requests=3, input_bytes=1500, elapsed_ms=20),
            CaseRun(case="progress_only", status="completed", extraction_sources=["progress"], entries=[],
                    answers=[Answer(question="no_rule", text="本场未确定统一规范。", cited_sources=[],
                                    prompt_sources=[], entries=[])],
                    requests=2, input_bytes=400, elapsed_ms=14),
        ],
    ) for variant, entry in variants.items()]
    seed = digest("example seed")
    packet, mapping = build_packet(dataset, runs, seed)
    key = PacketKey(seed=seed, packet=fingerprint(packet), runs=run_fingerprint(runs))
    judgments = []
    for blind_id, (_, variant, case, _) in mapping.items():
        baseline_error = variant == "baseline"
        if case.id == "progress_only":
            entries = []
            answers = [AnswerJudgment(question="no_rule", correct=True, complete_evidence=True, issues=[])]
        else:
            entries = [EntryJudgment(
                id="entry-1", expectation="order", outcome="wrong" if baseline_error else "correct",
                complete_evidence=not baseline_error, issues=["reversed_order"] if baseline_error else [],
            )]
            answers = [
                AnswerJudgment(question="before_archive", correct=not baseline_error,
                               complete_evidence=not baseline_error, issues=["reversed_order"] if baseline_error else []),
                AnswerJudgment(question="which_record", correct=variant == "detailed",
                               complete_evidence=variant == "detailed", issues=[]),
            ]
        judgments.append(Judgment(blind_id=blind_id, entries=entries, answers=answers))
    return dataset, runs, key, Review(packet=key.packet, judgments=judgments)


def _read(path, model):
    return model.model_validate_json(path.read_bytes())


def _write_json(path, value):
    """Create private files with owner-only permissions from the first write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
        output.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _within_private_dir(private_dir, paths):
    root = private_dir.resolve() if private_dir else None
    require(root and root != root.parent, "real-data files require a dedicated --private-dir")
    require(all(path.resolve().is_relative_to(root) and path.resolve() != root for path in paths if path),
            "private files must stay in the isolated directory")
    require(root.is_dir(), "the isolated directory must already exist")
    for path in [root, *(path.resolve() for path in paths if path and path.exists())]:
        metadata = path.stat()
        require(metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077,
                "the isolated directory and existing private files must be accessible only to their owner")


def _print(report, output=None):
    if output:
        _write_json(output, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def _ask_cli(args):
    paths = [args.dataset, args.authorization, *args.runs, args.key, args.packet, args.review]
    if args.private_dir:
        _within_private_dir(args.private_dir, paths)
    dataset = _read(args.dataset, AskDataset)
    require(dataset.scope != "real" or args.private_dir, "real-data files require --private-dir")
    auth = _read(args.authorization, AskAuthorization) if args.authorization else None
    preflight_ask(dataset, auth)
    runs = [_read(path, AskRun) for path in args.runs]
    if args.command == "ask-packet":
        require(args.packet and args.key.resolve() != args.packet.resolve(),
                "Ask packet and private key need different files")
        require(not args.key.exists() and not args.packet.exists(), "Ask packet or key already exists")
        seed = secrets.token_hex(32)
        packet, mapping = build_ask_packet(dataset, runs, seed, auth)
        key = PacketKey(seed=seed, packet=fingerprint(packet), runs=ask_run_fingerprint(runs))
        _write_json(args.key, key.model_dump(mode="json"))
        _write_json(args.packet, {**packet, "packet": key.packet})
        _print({"status": "packet_ready", "review_turns": len(mapping), "packet": key.packet})
    else:
        require(args.review is not None, "Ask score requires a completed review")
        _print(score_ask(dataset, runs, _read(args.key, PacketKey), _read(args.review, AskReview), auth),
               args.output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("example", help="score the built-in synthetic example; uses no files or model")
    commands.add_parser("schema", help="print the private input and export JSON schemas")
    for command, help_text in [
        ("freeze", "validate the case split, permissions and frozen input"),
        ("packet", "verify offline run exports and prepare a private blind reviewer packet"),
        ("score", "score submitted reviewer judgments and print the redacted report"),
    ]:
        sub = commands.add_parser(command, help=help_text)
        sub.add_argument("--dataset", type=Path, required=True)
        sub.add_argument("--authorization", type=Path, help="operator-approved exact source and recipient grants")
        sub.add_argument("--private-dir", type=Path, help="required for real dataset inputs and private outputs")
        if command in {"packet", "score"}:
            sub.add_argument("--frozen", type=Path, required=True, help="manifest previously produced by freeze")
            sub.add_argument("--runs", type=Path, nargs="*", default=[], help="one exported JSON Run per available variant")
            sub.add_argument("--key", type=Path, required=True, help="private key file; withhold it from reviewer")
        if command == "packet":
            sub.add_argument("--packet", type=Path, required=True, help="private reviewer packet output")
        else:
            sub.add_argument("--output", type=Path, required=command == "freeze", help="redacted report output")
        if command == "score":
            sub.add_argument("--review", type=Path, required=True, help="reviewer's completed JSON Review")
    for command in ("ask-packet", "ask-score"):
        sub = commands.add_parser(command, help="prepare or score a private archive/recall comparison")
        sub.add_argument("--dataset", type=Path, required=True)
        sub.add_argument("--authorization", type=Path)
        sub.add_argument("--private-dir", type=Path)
        sub.add_argument("--runs", type=Path, nargs="*", default=[])
        sub.add_argument("--key", type=Path, required=True)
        sub.add_argument("--packet", type=Path, required=command == "ask-packet")
        sub.add_argument("--review", type=Path, required=command == "ask-score")
        sub.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "schema":
        _print({model.__name__: model.model_json_schema()
                for model in (Dataset, Authorization, Run, PacketKey, Review,
                              AskDataset, AskAuthorization, AskRun, AskReview)})
        return 0
    if args.command in {None, "example"}:
        _print(score(*synthetic_example()))
        return 0

    try:
        if args.command in {"ask-packet", "ask-score"}:
            _ask_cli(args)
            return 0
        if args.private_dir:
            _within_private_dir(args.private_dir, [args.dataset, args.authorization,
                                *getattr(args, "runs", []), getattr(args, "key", None),
                                getattr(args, "packet", None), getattr(args, "review", None),
                                getattr(args, "frozen", None)])
        dataset = _read(args.dataset, Dataset)
        require(dataset.scope != "real" or args.private_dir, "real-data files require --private-dir")
        auth = _read(args.authorization, Authorization) if args.authorization else None
        if args.command == "freeze":
            preflight(dataset, auth)
            _print({"schema": 1, "scope": dataset.scope, "freeze": record_hash(dataset), "coverage": _gate_counts(dataset),
                    "real_semantic_status": "not_run"}, args.output)
        else:
            preflight(dataset, auth)  # Check approval before reading model outputs or review data.
            freeze = json.loads(args.frozen.read_bytes())
            require(isinstance(freeze, dict) and freeze.get("freeze") == record_hash(dataset),
                    "frozen dataset changed; previous runs are not comparable")
            runs = [_read(path, Run) for path in args.runs]
            if args.command == "packet":
                require(args.key.resolve() != args.packet.resolve(), "packet and private key need different files")
                require(not args.key.exists() and not args.packet.exists(), "packet or key already exists")
                seed = secrets.token_hex(32)
                packet, _ = build_packet(dataset, runs, seed, auth)
                key = PacketKey(seed=seed, packet=fingerprint(packet), runs=run_fingerprint(runs))
                _write_json(args.key, key.model_dump(mode="json"))
                _write_json(args.packet, {**packet, "packet": key.packet})
                _print({"status": "packet_ready", "review_cases": len(packet["cases"]), "packet": key.packet})
            else:
                _print(score(dataset, runs, _read(args.key, PacketKey), _read(args.review, Review), auth), args.output)
    except (ValidationError, json.JSONDecodeError, OSError):
        print("Evaluation input or output failed validation. Check the schema and private files.", file=sys.stderr)
        return 2
    except ValueError as exc:
        # Errors raised by require() and indexed() contain only fixed labels.
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
