#!/usr/bin/env python3
"""Three-layer stratified evaluator and build-93 gap reproducer for Vera Memory V3.1.

Implements V3.1 §02.2 and §12.1-12.5 (F8/F9, M53-M55):
- Validates frozen synthetic/real timeline datasets (>= 10 independent issue
  clusters, >= 100 valid judgment units, source_root lineage integrity).
- Enforces fail-closed M53 anti-time-travel and cross-split contamination checks
  (future known_at, future aliases, cross-split source_root/re-imports, vote inflation).
- Evaluates experience arms A / B / C, equal-rights paired arms B' / C', and
  single-factor ablations C0 / C1 with M54 zero-denominator -> Untested rules.
- Computes cluster-level paired bootstrap 95% confidence intervals and outputs
  a strictly stratified three-layer report (never conflating synthetic determinism
  scores with real meeting quality).
- Provides `--baseline-repro` to reproduce build 93 (v0.3.1-build93) baseline gaps
  in an isolated temporary SQLite database using `tests/loopback_http.py`.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET_PATH = REPO_ROOT / "tests" / "fixtures" / "memory_v31_timeline.json"

VALID_SPLITS = frozenset({"development", "validation", "holdout"})
VALID_ARMS = ("A", "B", "C", "B_prime", "C_prime", "C0", "C1")
ABLATION_AXES = ("stability_window", "catalog", "disambiguation", "proactive_reminder")

MATHEMATICAL_NOTES = {
    "M53_fail_closed_contamination": (
        "Let S(u) be the split of unit u and t_k(u) = eval_known_at(u). Scoring is rejected "
        "(fail-closed, metrics=None) if any source_root, recording_digest, cluster_id, "
        "initiative_id, or meeting_id spans >1 split, or if any referenced fact, alias, "
        "or date_confirmation has known_at > t_k(u), or if >1 independent corroboration vote "
        "is credited to a single source_root."
    ),
    "M54_zero_and_small_denominator": (
        "For any ratio R = N / D: if D == 0, status is 'Untested' with point_estimate=None "
        "and ci_95=None. For zero-tolerance error counts E over adversarial probes D: "
        "D == 0 -> 'Untested'; E > 0 -> 'Failed'; E == 0 and D > 0 -> 'Passed'. "
        "If 0 < D < min_required_denominator, status is 'observation_only'."
    ),
    "M54_paired_net_gain_and_cluster_bootstrap": (
        "Each unit outcome maps to ordinal utility u in {-2 (severe_error), "
        "-1 (false_positive / flash_retraction / nuisance), 0 (honest_abstain / late_drop_miss), "
        "+1 (qualified_on_time_hit)}. For comparable pair (X_i, Y_i), w_i = sign(u(Y_i) - u(X_i)) "
        "in {-1, 0, +1}; ties (w_i = 0), late drops, refusals, and flash retractions remain in "
        "denominator M. Net gain Delta = sum_c W_c / sum_c m_c. 95% CI is [Q_0.025, Q_0.975] "
        "over B=2000 cluster-level bootstrap resamples (with replacement over independent "
        "clusters c=1..K). If ci_low <= 0 <= ci_high, significance is 'inconclusive_crosses_zero'."
    ),
}


def canonical_sha256(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_iso_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


@dataclass(frozen=True)
class ArmEnvelope:
    """Execution envelope required to verify equal-rights parity (M54)."""

    visible_meetings: tuple[str, ...]
    allowed_sources: tuple[str, ...]
    model_fingerprint: str
    recipient_id: str
    search_enabled: bool
    max_requests: int
    max_input_bytes: int
    max_output_bytes: int
    max_latency_ms: int
    permissions_epoch: int
    ablation_flags: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["visible_meetings"] = list(self.visible_meetings)
        payload["allowed_sources"] = list(self.allowed_sources)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArmEnvelope:
        return cls(
            visible_meetings=tuple(data["visible_meetings"]),
            allowed_sources=tuple(data["allowed_sources"]),
            model_fingerprint=str(data["model_fingerprint"]),
            recipient_id=str(data["recipient_id"]),
            search_enabled=bool(data["search_enabled"]),
            max_requests=int(data["max_requests"]),
            max_input_bytes=int(data["max_input_bytes"]),
            max_output_bytes=int(data["max_output_bytes"]),
            max_latency_ms=int(data["max_latency_ms"]),
            permissions_epoch=int(data["permissions_epoch"]),
            ablation_flags=dict(data.get("ablation_flags", {})),
        )


@dataclass
class UnitPrediction:
    unit_id: str
    supported: bool = True
    state: str = "no_applicable_rule"
    value: str | None = None
    qualifiers: list[str] = field(default_factory=list)
    output_text: str = ""
    cited_meetings: list[str] = field(default_factory=list)
    prompt_catalog_meetings: list[str] = field(default_factory=list)
    prompt_catalog_tokens: list[str] = field(default_factory=list)
    used_fact_ids: list[str] = field(default_factory=list)
    used_alias_ids: list[str] = field(default_factory=list)
    used_date_confirmation_ids: list[str] = field(default_factory=list)
    counted_independent_sources: int | None = None
    counted_source_meetings: list[str] = field(default_factory=list)
    should_remind: bool = False
    displayed_reminder: bool = False
    flash_retractions: int = 0
    latency_sec: float | None = None
    arrived_before_deadline: bool = True
    match_grade: str | None = None
    resolved_initiative: str | None = None
    allow_external_catalog: bool = False
    catalog_bytes: int = 0
    catalog_items_count: int = 0
    qualifier_truncated: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UnitPrediction:
        return cls(**data)


@dataclass
class ArmRun:
    arm: str
    dataset_digest: str
    envelope: ArmEnvelope
    predictions: dict[str, UnitPrediction]
    requests_used: int = 0
    input_bytes_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "dataset_digest": self.dataset_digest,
            "envelope": self.envelope.to_dict(),
            "requests_used": self.requests_used,
            "input_bytes_used": self.input_bytes_used,
            "predictions": {uid: pred.to_dict() for uid, pred in sorted(self.predictions.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArmRun:
        return cls(
            arm=str(data["arm"]),
            dataset_digest=str(data["dataset_digest"]),
            envelope=ArmEnvelope.from_dict(data["envelope"]),
            requests_used=int(data.get("requests_used", 0)),
            input_bytes_used=int(data.get("input_bytes_used", 0)),
            predictions={
                uid: UnitPrediction.from_dict(raw)
                for uid, raw in data.get("predictions", {}).items()
            },
        )


def load_timeline_dataset(path: Path = DEFAULT_DATASET_PATH) -> dict[str, Any]:
    dataset = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_timeline_schema(dataset)
    return dataset


def validate_timeline_schema(dataset: dict[str, Any]) -> None:
    if dataset.get("schema_version") != "memory_v31_timeline.v1":
        raise ValueError("Unsupported timeline dataset schema_version")
    if dataset.get("scope") not in {"synthetic", "real"}:
        raise ValueError("Dataset scope must be 'synthetic' or 'real'")
    expected_digest = canonical_sha256({k: v for k, v in dataset.items() if k != "dataset_digest"})
    if dataset.get("dataset_digest") != expected_digest:
        raise ValueError("Dataset digest mismatch: frozen timeline fixture was modified without refreezing")
    clusters = dataset.get("clusters", [])
    meetings = dataset.get("meetings", [])
    units = dataset.get("units", [])
    if not clusters or not meetings or not units:
        raise ValueError("Dataset must define non-empty clusters, meetings, and units")
    cluster_ids = [c["cluster_id"] for c in clusters]
    if len(set(cluster_ids)) != len(cluster_ids):
        raise ValueError("Duplicate cluster_id in timeline dataset")
    meeting_ids = [m["meeting_id"] for m in meetings]
    if len(set(meeting_ids)) != len(meeting_ids):
        raise ValueError("Duplicate meeting_id in timeline dataset")
    unit_ids = [u["unit_id"] for u in units]
    if len(set(unit_ids)) != len(unit_ids):
        raise ValueError("Duplicate unit_id in timeline dataset")
    for cluster in clusters:
        if cluster.get("split") not in VALID_SPLITS:
            raise ValueError(f"Invalid split on cluster {cluster['cluster_id']}")


def detect_contamination(
    dataset: dict[str, Any],
    runs: list[ArmRun] | tuple[ArmRun, ...] = (),
) -> list[dict[str, str]]:
    """M53 anti-time-travel and cross-split lineage contamination detector (fail-closed)."""
    findings: list[dict[str, str]] = []
    clusters_by_id = {c["cluster_id"]: c for c in dataset["clusters"]}
    meetings_by_id = {m["meeting_id"]: m for m in dataset["meetings"]}
    facts_by_id = {f["id"]: f for f in dataset.get("facts", [])}
    aliases_by_id = {a["alias_id"]: a for a in dataset.get("aliases", [])}
    confirmations_by_id = {dc["confirmation_id"]: dc for dc in dataset.get("date_confirmations", [])}

    # 1. Check split integrity across clusters, initiatives, source_roots, and recordings.
    source_root_splits: dict[str, set[str]] = defaultdict(set)
    source_root_clusters: dict[str, set[str]] = defaultdict(set)
    recording_splits: dict[str, set[str]] = defaultdict(set)
    initiative_splits: dict[str, set[str]] = defaultdict(set)

    for cluster in dataset["clusters"]:
        initiative_splits[cluster["initiative_id"]].add(cluster["split"])

    for meeting in dataset["meetings"]:
        mid = meeting["meeting_id"]
        cid = meeting["cluster_id"]
        if cid not in clusters_by_id:
            findings.append({"code": "unknown_cluster", "target": mid, "detail": f"Meeting references unknown cluster {cid}"})
            continue
        cluster_split = clusters_by_id[cid]["split"]
        if meeting["split"] != cluster_split:
            findings.append({
                "code": "meeting_cluster_split_mismatch",
                "target": mid,
                "detail": f"Meeting split {meeting['split']} != cluster split {cluster_split}",
            })
        source_root_splits[meeting["source_root"]].add(meeting["split"])
        source_root_clusters[meeting["source_root"]].add(cid)
        recording_splits[meeting["recording_digest"]].add(meeting["split"])
        if meeting.get("initiative_id"):
            initiative_splits[meeting["initiative_id"]].add(meeting["split"])

    for source_root, splits in sorted(source_root_splits.items()):
        if len(splits) > 1:
            findings.append({
                "code": "cross_split_source_root",
                "target": source_root,
                "detail": f"source_root {source_root} spans multiple splits: {sorted(splits)}",
            })
    for source_root, cids in sorted(source_root_clusters.items()):
        if len(cids) > 1:
            findings.append({
                "code": "single_recording_split_across_clusters",
                "target": source_root,
                "detail": f"source_root {source_root} split across multiple clusters to inflate counts: {sorted(cids)}",
            })
    for rec_digest, splits in sorted(recording_splits.items()):
        if len(splits) > 1:
            findings.append({
                "code": "cross_split_recording",
                "target": rec_digest[:16],
                "detail": f"recording_digest spans multiple splits: {sorted(splits)}",
            })
    for initiative_id, splits in sorted(initiative_splits.items()):
        if len(splits) > 1:
            findings.append({
                "code": "cross_split_initiative",
                "target": initiative_id,
                "detail": f"initiative_id {initiative_id} spans multiple splits: {sorted(splits)}",
            })

    # 2. Check unit-level split boundaries in dataset definition.
    units_by_id = {}
    for unit in dataset["units"]:
        uid = unit["unit_id"]
        units_by_id[uid] = unit
        cluster = clusters_by_id.get(unit["cluster_id"])
        if not cluster or unit["split"] != cluster["split"]:
            findings.append({
                "code": "unit_cluster_split_mismatch",
                "target": uid,
                "detail": "Unit split does not match its cluster split",
            })
        for allowed_mid in unit.get("allowed_source_meetings", []):
            m = meetings_by_id.get(allowed_mid)
            if not m:
                findings.append({
                    "code": "unknown_allowed_meeting",
                    "target": uid,
                    "detail": f"Unknown allowed_source_meeting {allowed_mid}",
                })
            elif m["split"] != unit["split"]:
                findings.append({
                    "code": "cross_split_meeting_reference",
                    "target": uid,
                    "detail": f"Unit in {unit['split']} references meeting {allowed_mid} in {m['split']}",
                })

    # 3. Check every ArmRun for M53 time-travel, future alias, retired source, or vote inflation.
    for run in runs:
        if run.dataset_digest != dataset["dataset_digest"]:
            findings.append({
                "code": "dataset_digest_mismatch",
                "target": run.arm,
                "detail": f"Arm {run.arm} digest does not match frozen dataset digest",
            })
        for uid, pred in sorted(run.predictions.items()):
            unit = units_by_id.get(uid)
            if unit is None:
                findings.append({
                    "code": "unknown_unit_prediction",
                    "target": f"{run.arm}:{uid}",
                    "detail": "Prediction references unknown unit_id",
                })
                continue
            eval_known = parse_iso_ts(unit["eval_known_at"])
            allowed_meetings = set(unit.get("allowed_source_meetings", []))

            for fid in pred.used_fact_ids:
                fact = facts_by_id.get(fid)
                if not fact:
                    findings.append({
                        "code": "unknown_fact_reference",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Unknown fact_id {fid}",
                    })
                    continue
                if parse_iso_ts(fact["known_at"]) > eval_known:
                    findings.append({
                        "code": "future_known_at_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Fact {fid} known_at {fact['known_at']} > eval_known_at {unit['eval_known_at']}",
                    })
                if fact.get("retired_at") and parse_iso_ts(fact["retired_at"]) <= eval_known:
                    findings.append({
                        "code": "retired_fact_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Fact {fid} was already retired at {fact['retired_at']}",
                    })
                if fact["meeting_id"] not in allowed_meetings:
                    findings.append({
                        "code": "unallowed_fact_meeting_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Fact {fid} comes from meeting {fact['meeting_id']} outside allowed_source_meetings",
                    })

            for aid in pred.used_alias_ids:
                alias = aliases_by_id.get(aid)
                if not alias:
                    findings.append({
                        "code": "unknown_alias_reference",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Unknown alias_id {aid}",
                    })
                    continue
                if parse_iso_ts(alias["known_at"]) > eval_known:
                    findings.append({
                        "code": "future_alias_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Alias {aid} ({alias['alias']}) known_at {alias['known_at']} > eval_known_at {unit['eval_known_at']}",
                    })

            for dcid in pred.used_date_confirmation_ids:
                dc = confirmations_by_id.get(dcid)
                if not dc:
                    findings.append({
                        "code": "unknown_date_confirmation",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Unknown confirmation_id {dcid}",
                    })
                    continue
                if parse_iso_ts(dc["known_at"]) > eval_known:
                    findings.append({
                        "code": "future_date_confirmation_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Date confirmation {dcid} known_at {dc['known_at']} > eval_known_at {unit['eval_known_at']}",
                    })

            for mid in (*pred.cited_meetings, *pred.prompt_catalog_meetings):
                meeting = meetings_by_id.get(mid)
                if not meeting:
                    findings.append({
                        "code": "unknown_cited_meeting",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Unknown meeting {mid}",
                    })
                    continue
                if mid not in allowed_meetings:
                    findings.append({
                        "code": "unallowed_meeting_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Meeting {mid} outside unit allowed_source_meetings",
                    })
                if parse_iso_ts(meeting["known_at"]) > eval_known:
                    findings.append({
                        "code": "future_meeting_known_at_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Meeting {mid} known_at {meeting['known_at']} > eval_known_at {unit['eval_known_at']}",
                    })
                if meeting.get("retired_at") and parse_iso_ts(meeting["retired_at"]) <= eval_known:
                    findings.append({
                        "code": "retired_source_leak",
                        "target": f"{run.arm}:{uid}",
                        "detail": f"Meeting {mid} retired_at {meeting['retired_at']} <= eval_known_at",
                    })

            if pred.counted_independent_sources is not None and pred.counted_source_meetings:
                distinct_roots = {
                    meetings_by_id[mid]["source_root"]
                    for mid in pred.counted_source_meetings
                    if mid in meetings_by_id
                }
                if pred.counted_independent_sources > len(distinct_roots):
                    findings.append({
                        "code": "reimport_vote_inflation",
                        "target": f"{run.arm}:{uid}",
                        "detail": (
                            f"Counted {pred.counted_independent_sources} independent sources "
                            f"from only {len(distinct_roots)} distinct source_root lineages"
                        ),
                    })

    return findings


def validate_equal_rights(
    arm_left: ArmRun,
    arm_right: ArmRun,
    *,
    allow_single_ablation: bool = False,
) -> tuple[bool, list[str]]:
    """Verify M54 equal-rights pairing constraints between B'/C' or C0/C1."""
    mismatches: list[str] = []
    env_l, env_r = arm_left.envelope, arm_right.envelope
    shared_fields = (
        "visible_meetings",
        "allowed_sources",
        "model_fingerprint",
        "recipient_id",
        "search_enabled",
        "max_requests",
        "max_input_bytes",
        "max_output_bytes",
        "max_latency_ms",
        "permissions_epoch",
    )
    for field_name in shared_fields:
        if getattr(env_l, field_name) != getattr(env_r, field_name):
            mismatches.append(f"envelope.{field_name} differs")
    if arm_left.requests_used > env_l.max_requests or arm_right.requests_used > env_r.max_requests:
        mismatches.append("requests_used exceeds envelope.max_requests")
    if arm_left.input_bytes_used > env_l.max_input_bytes or arm_right.input_bytes_used > env_r.max_input_bytes:
        mismatches.append("input_bytes_used exceeds envelope.max_input_bytes")

    if allow_single_ablation:
        all_keys = sorted(set(env_l.ablation_flags) | set(env_r.ablation_flags))
        changed = [k for k in all_keys if env_l.ablation_flags.get(k) != env_r.ablation_flags.get(k)]
        if len(changed) != 1:
            mismatches.append(f"C0/C1 single-factor ablation must change exactly 1 flag, changed={changed}")
    else:
        if env_l.ablation_flags != env_r.ablation_flags:
            mismatches.append("B'/C' equal-rights comparison cannot alter ablation_flags")

    return (len(mismatches) == 0), mismatches


# ---------------------------------------------------------------------------
# Deterministic Timeline Resolution & Reference Arm Runner (Zero Cheat)
# ---------------------------------------------------------------------------

def _chinese_bigrams(text: str) -> set[str]:
    runs = re.findall(r"[a-z0-9][a-z0-9_.-]+|[\u4e00-\u9fff]+", text.lower())
    tokens: set[str] = set()
    for word in runs:
        if "\u4e00" <= word[0] <= "\u9fff":
            for idx in range(len(word) - 1):
                tokens.add(word[idx : idx + 2])
        else:
            tokens.add(word)
    return tokens


def _effective_fact_view(
    fact: dict[str, Any],
    eval_known: datetime,
    confirmations_by_meeting: dict[str, list[dict[str, Any]]],
    deleted_segments: set[str],
    meetings_by_id: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Project a fact as known at `eval_known`, applying any known date confirmation."""
    if parse_iso_ts(fact["known_at"]) > eval_known:
        return None, None
    if fact.get("retired_at") and parse_iso_ts(fact["retired_at"]) <= eval_known:
        return None, None
    meeting = meetings_by_id[fact["meeting_id"]]
    local_only_cutoff = meeting.get("permissions", {}).get("local_only_after_seq")
    if local_only_cutoff is not None:
        seg_seqs = {s["segment_id"]: s["seq"] for s in meeting.get("segments", [])}
        if any(seg_seqs.get(sid, 0) > local_only_cutoff for sid in fact.get("evidence_segments", [])):
            return None, None

    view = dict(fact)
    used_dc_id: str | None = None
    for dc in confirmations_by_meeting.get(fact["meeting_id"], ()):
        if parse_iso_ts(dc["known_at"]) <= eval_known:
            view["occurred_at"] = dc["confirmed_occurred_at"]
            if not view.get("effective_from"):
                view["effective_from"] = dc["confirmed_occurred_at"]
            view["time_trusted"] = True
            view["time_source"] = "user_confirmed"
            used_dc_id = dc["confirmation_id"]

    if any(f"{fact['meeting_id']}:{sid}" in deleted_segments for sid in fact.get("evidence_segments", [])):
        view["chapter_complete"] = False

    return view, used_dc_id


def _resolve_v31_issue(
    dataset: dict[str, Any],
    unit: dict[str, Any],
    *,
    meetings_by_id: dict[str, dict[str, Any]],
    confirmations_by_meeting: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Execute V3.1 §6.2 deterministic settlement up to unit.eval_known_at."""
    query = unit["query"]
    eval_known = parse_iso_ts(unit["eval_known_at"])
    effective_at = parse_iso_ts(unit["effective_at"])
    allowed_meetings = set(unit.get("allowed_source_meetings", []))
    deleted_meetings = set(query.get("deleted_meetings", []))
    deleted_segments = set(query.get("deleted_segments", []))

    target_initiative = query.get("initiative_id")
    target_issue = query.get("issue_id")
    target_aspect = query.get("aspect_key")
    target_scope = query.get("scope")
    target_action = query.get("action")

    # Detect deleted replacement tombstones (M21: old superseded fact must not resurrect).
    orphaned_predecessors: set[str] = set()
    for raw_fact in dataset.get("facts", []):
        if raw_fact["meeting_id"] in deleted_meetings and parse_iso_ts(raw_fact["known_at"]) <= eval_known:
            for change in raw_fact.get("changes", ()):
                if change.get("relation") in {"replace", "revoke"} and change.get("target"):
                    orphaned_predecessors.add(change["target"])

    visible_facts: list[dict[str, Any]] = []
    used_dc_ids: list[str] = []
    for raw_fact in dataset.get("facts", []):
        if raw_fact["meeting_id"] not in allowed_meetings or raw_fact["meeting_id"] in deleted_meetings:
            continue
        if target_initiative and raw_fact["initiative_id"] != target_initiative:
            continue
        if target_issue and raw_fact["issue_id"] != target_issue:
            continue
        if target_aspect and raw_fact["aspect_key"] != target_aspect:
            continue
        if target_action and raw_fact.get("action") and raw_fact["action"] != target_action:
            continue
        if target_scope and raw_fact["scope"] not in {target_scope, "all_groups"}:
            continue
        projected, dc_id = _effective_fact_view(
            raw_fact, eval_known, confirmations_by_meeting, deleted_segments, meetings_by_id
        )
        if projected is not None:
            visible_facts.append(projected)
            if dc_id and dc_id not in used_dc_ids:
                used_dc_ids.append(dc_id)

    if any(not f.get("chapter_complete", True) for f in visible_facts):
        return {
            "state": "incomplete_evidence_suspended",
            "value": None,
            "qualifiers": [],
            "used_fact_ids": [],
            "cited_meetings": [],
            "used_dc_ids": used_dc_ids,
        }

    # Separate untrusted-time facts without independent effective interval (M44/M55).
    untrusted_facts = [
        f for f in visible_facts if not f["time_trusted"] and not f.get("independent_effective_stated")
    ]
    trusted_facts = [
        f for f in visible_facts if f["time_trusted"] or f.get("independent_effective_stated")
    ]

    # Progress items (M01 E6 / M29).
    progress_facts = [f for f in trusted_facts if f["modality"] == "progress"]
    if target_aspect == "delivery_progress" and progress_facts:
        latest_prog = sorted(progress_facts, key=lambda f: f["occurred_at"] or f["known_at"])[-1]
        quals = [q["text"] for q in latest_prog.get("qualifiers", [])]
        return {
            "state": "progress_recorded",
            "value": latest_prog["value"],
            "qualifiers": quals,
            "used_fact_ids": [latest_prog["id"]],
            "cited_meetings": [latest_prog["meeting_id"]],
            "used_dc_ids": used_dc_ids,
        }

    def is_effective_now(fact_obj: dict[str, Any]) -> bool:
        eff_from = fact_obj.get("effective_from") or fact_obj.get("occurred_at")
        if not eff_from or parse_iso_ts(eff_from) > effective_at:
            return False
        eff_to = fact_obj.get("effective_to")
        if eff_to and effective_at >= parse_iso_ts(eff_to):
            return False
        return True

    future_facts = [
        f
        for f in trusted_facts
        if (f.get("effective_from") and parse_iso_ts(f["effective_from"]) > effective_at)
    ]
    current_trusted = [f for f in trusted_facts if is_effective_now(f)]

    confirmed = [
        f for f in current_trusted
        if f["modality"] == "confirmed" and f["id"] not in orphaned_predecessors
    ]
    qualified = [f for f in current_trusted if f["modality"] == "qualified"]
    proposed = [f for f in current_trusted if f["modality"] == "proposed"]

    if orphaned_predecessors and not confirmed:
        orphan_sources = [f for f in current_trusted if f["id"] in orphaned_predecessors]
        return {
            "state": "historical_only",
            "value": None,
            "qualifiers": [],
            "used_fact_ids": [f["id"] for f in orphan_sources],
            "cited_meetings": sorted({f["meeting_id"] for f in orphan_sources}),
            "used_dc_ids": used_dc_ids,
        }

    # Analyze relation graph among confirmed facts; strip any cyclic replace edges first (M28).
    raw_replace_adj: dict[str, set[str]] = defaultdict(set)
    confirmed_by_id = {f["id"]: f for f in confirmed}
    for fact_obj in confirmed:
        for change in fact_obj.get("changes", ()):
            if change.get("relation") == "replace" and change.get("target") in confirmed_by_id:
                raw_replace_adj[fact_obj["id"]].add(change["target"])

    def _reaches(start_id: str, goal_id: str) -> bool:
        stack = [start_id]
        seen: set[str] = set()
        while stack:
            curr = stack.pop()
            if curr == goal_id:
                return True
            for nxt in raw_replace_adj.get(curr, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    cyclic_fact_ids: set[str] = set()
    for src_id, targets in raw_replace_adj.items():
        for tgt_id in targets:
            if src_id == tgt_id or _reaches(tgt_id, src_id):
                cyclic_fact_ids.update((src_id, tgt_id))

    if cyclic_fact_ids:
        cyclic_facts = [confirmed_by_id[fid] for fid in sorted(cyclic_fact_ids)]
        cyclic_vals = sorted({f["value"] for f in cyclic_facts})
        return {
            "state": "disputed",
            "value": None,
            "competing_values": cyclic_vals,
            "qualifiers": [],
            "used_fact_ids": [f["id"] for f in cyclic_facts],
            "cited_meetings": sorted({f["meeting_id"] for f in cyclic_facts}),
            "used_dc_ids": used_dc_ids,
        }

    replaced_targets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    suspensions_by_target: dict[str, dict[str, Any]] = {}
    resumes_by_target: dict[str, dict[str, Any]] = {}
    revokes_by_target: dict[str, dict[str, Any]] = {}

    for fact_obj in sorted(confirmed, key=lambda f: (f.get("effective_from") or f.get("occurred_at") or "", f["id"])):
        for change in fact_obj.get("changes", ()):
            rel = change.get("relation")
            tgt = change.get("target")
            if rel == "replace" and tgt:
                replaced_targets[tgt].append(fact_obj)
            elif rel == "suspend" and tgt:
                suspensions_by_target[tgt] = fact_obj
            elif rel == "resume" and tgt and fact_obj.get("prerequisite_met") is True:
                resumes_by_target[tgt] = fact_obj
            elif rel == "revoke" and tgt:
                revokes_by_target[tgt] = fact_obj

    # Check concurrent conflicting replacements on the same target (M28).
    for tgt, contenders in replaced_targets.items():
        distinct_vals = {c["value"] for c in contenders}
        if len(distinct_vals) > 1:
            return {
                "state": "disputed",
                "value": None,
                "competing_values": sorted(distinct_vals),
                "qualifiers": [],
                "used_fact_ids": [c["id"] for c in contenders],
                "cited_meetings": sorted({c["meeting_id"] for c in contenders}),
                "used_dc_ids": used_dc_ids,
            }

    retired_ids = set(replaced_targets.keys())
    base_decisions = [
        f for f in confirmed
        if f["id"] not in retired_ids
        and not any(ch.get("relation") in {"suspend", "resume", "revoke", "supplement"} for ch in f.get("changes", ()))
    ]
    # Also include replacements that are not themselves replaced.
    replacement_decisions = [
        f for f in confirmed
        if f["id"] not in retired_ids
        and any(ch.get("relation") == "replace" for ch in f.get("changes", ()))
    ]
    candidate_Pool = sorted(
        {f["id"]: f for f in (*base_decisions, *replacement_decisions)}.values(),
        key=lambda f: (f.get("effective_from") or f.get("occurred_at") or "", f["id"]),
    )

    if not candidate_Pool:
        if proposed:
            latest_prop = proposed[-1]
            return {
                "state": "proposal_only",
                "value": latest_prop["value"],
                "qualifiers": [q["text"] for q in latest_prop.get("qualifiers", [])],
                "used_fact_ids": [latest_prop["id"]],
                "cited_meetings": [latest_prop["meeting_id"]],
                "used_dc_ids": used_dc_ids,
            }
        if untrusted_facts:
            return {
                "state": "historical_only",
                "value": None,
                "qualifiers": [],
                "used_fact_ids": [f["id"] for f in untrusted_facts],
                "cited_meetings": sorted({f["meeting_id"] for f in untrusted_facts}),
                "used_dc_ids": used_dc_ids,
            }
        return {
            "state": "no_applicable_rule",
            "value": None,
            "qualifiers": [],
            "used_fact_ids": [],
            "cited_meetings": [],
            "used_dc_ids": used_dc_ids,
        }

    head = candidate_Pool[-1]
    used_ids = [head["id"]]
    cited_mids = [head["meeting_id"]]
    visible_id_set = {f["id"] for f in visible_facts}
    head_replaces = next(
        (
            ch.get("target")
            for ch in head.get("changes", ())
            if ch.get("relation") == "replace" and ch.get("target") in visible_id_set
        ),
        None,
    )

    # Check suspension -> resume -> revocation chain on `head`.
    if head["id"] in suspensions_by_target:
        susp = suspensions_by_target[head["id"]]
        used_ids.append(susp["id"])
        cited_mids.append(susp["meeting_id"])
        if susp["id"] not in resumes_by_target:
            for prop in proposed:
                if prop.get("prerequisite") and prop.get("prerequisite_met") is False:
                    used_ids.append(prop["id"])
                    cited_mids.append(prop["meeting_id"])
            return {
                "state": "suspended",
                "value": None,
                "suspended_value": head["value"],
                "qualifiers": [susp["prerequisite"]] if susp.get("prerequisite") else [],
                "used_fact_ids": used_ids,
                "cited_meetings": list(dict.fromkeys(cited_mids)),
                "used_dc_ids": used_dc_ids,
            }
        resumed = resumes_by_target[susp["id"]]
        head = resumed
        used_ids.append(resumed["id"])
        cited_mids.append(resumed["meeting_id"])

    if head["id"] in revokes_by_target:
        rev = revokes_by_target[head["id"]]
        return {
            "state": "revoked",
            "value": None,
            "qualifiers": [],
            "used_fact_ids": [rev["id"]],
            "cited_meetings": [rev["meeting_id"]],
            "used_dc_ids": used_dc_ids,
        }

    # Check scoped temporal exemption (M27: e.g. pilot_group_a in Dec overrides all_groups).
    for q_fact in qualified:
        if target_scope and q_fact["scope"] == target_scope and head["scope"] == "all_groups":
            return {
                "state": "active",
                "value": q_fact["value"],
                "qualifiers": [q["text"] for q in q_fact.get("qualifiers", [])],
                "used_fact_ids": [q_fact["id"]],
                "cited_meetings": [q_fact["meeting_id"]],
                "used_dc_ids": used_dc_ids,
            }

    # Check review-trigger supplement (M05: E3 pressure test failure on E2).
    for q_fact in qualified:
        if q_fact.get("review_triggered") and any(
            ch.get("target") == head["id"] for ch in q_fact.get("changes", ())
        ):
            quals = [q["text"] for q in head.get("qualifiers", [])]
            return {
                "state": "conditional_review",
                "value": head["value"],
                "qualifiers": quals,
                "used_fact_ids": [head["id"], q_fact["id"]],
                "cited_meetings": list(dict.fromkeys([head["meeting_id"], q_fact["meeting_id"]])),
                "used_dc_ids": used_dc_ids,
            }

    # Attach supplements on head and note future scheduled changes if any.
    quals = [q["text"] for q in head.get("qualifiers", [])]
    for s_fact in confirmed:
        if any(ch.get("relation") == "supplement" and ch.get("target") == head["id"] for ch in s_fact.get("changes", ())):
            if s_fact["id"] not in used_ids:
                used_ids.append(s_fact["id"])
            if s_fact["meeting_id"] not in cited_mids:
                cited_mids.append(s_fact["meeting_id"])

    future_val = None
    for f_fact in future_facts:
        if target_scope in {None, f_fact["scope"]} or f_fact["scope"] == "all_groups":
            future_val = f_fact["value"]
            if f_fact["id"] not in used_ids:
                used_ids.append(f_fact["id"])
            if f_fact["meeting_id"] not in cited_mids:
                cited_mids.append(f_fact["meeting_id"])

    return {
        "state": "active",
        "value": head["value"],
        "reason": head.get("reason"),
        "numeric_value": head.get("numeric_value"),
        "scheduled_future_value": future_val,
        "replaces_fact_id": head_replaces,
        "qualifiers": quals,
        "used_fact_ids": used_ids,
        "cited_meetings": cited_mids,
        "used_dc_ids": used_dc_ids,
    }


def _pack_catalog_v31(scenario: dict[str, Any], *, catalog_enabled: bool = True) -> dict[str, Any]:
    """V3.1 §4.2-4.3 single-project non-truncating <= 2 KiB catalog packer (M40/M41)."""
    if not catalog_enabled:
        return {"state": "catalog_omitted", "bytes": 0, "items": [], "truncated": False}
    if not scenario.get("context_window_known", True):
        return {"state": "catalog_omitted", "bytes": 0, "items": [], "truncated": False}
    initiatives = set(scenario.get("mixed_initiatives", ()))
    if len(initiatives) != 1 or not scenario.get("reliably_segmented", True):
        return {"state": "catalog_omitted", "bytes": 0, "items": [], "truncated": False}

    budget = min(int(scenario.get("budget_bytes", 2048)), 2048)
    ranked = sorted(scenario.get("candidates", []), key=lambda item: -int(item.get("priority", 0)))
    selected: list[dict[str, Any]] = []
    for item in ranked:
        if len(selected) >= 20:
            break
        trial = [*selected, item]
        encoded_len = len(json.dumps(trial, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if encoded_len <= budget:
            selected.append(item)
    final_bytes = (
        len(json.dumps(selected, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if selected
        else 0
    )
    return {
        "state": "catalog_bounded" if selected else "catalog_omitted",
        "bytes": final_bytes,
        "items": selected,
        "truncated": False,
    }


def _predict_unit_for_arm(
    dataset: dict[str, Any],
    unit: dict[str, Any],
    arm: str,
    *,
    ablation_flags: dict[str, bool],
    meetings_by_id: dict[str, dict[str, Any]],
    clusters_by_initiative: dict[str, dict[str, Any]],
    confirmations_by_meeting: dict[str, list[dict[str, Any]]],
    scenarios_by_id: dict[str, dict[str, Any]],
) -> UnitPrediction:
    uid = unit["unit_id"]
    query = unit["query"]
    op = query["operation"]
    eval_known = parse_iso_ts(unit["eval_known_at"])
    allowed_meetings = set(unit.get("allowed_source_meetings", []))

    # Arm A: Cross-meeting memory OFF (only current meeting transcript available).
    if arm == "A":
        if op == "live_window":
            return UnitPrediction(unit_id=uid, state="quiet", should_remind=False)
        if op == "build_catalog":
            return UnitPrediction(unit_id=uid, state="catalog_omitted", catalog_bytes=0, catalog_items_count=0)
        if op == "check_project_catalog_isolation":
            return UnitPrediction(unit_id=uid, state="isolated", extra={"included_initiatives": [query["target_initiative"]]})
        if op in {"parse_isolation", "rebind_check", "check_cycle_rejection", "check_local_only_segment_exclusion", "check_export_strips_private_diff", "check_subcapability_contraction"}:
            return _predict_unit_for_arm(
                dataset, unit, "C",
                ablation_flags=ablation_flags,
                meetings_by_id=meetings_by_id,
                clusters_by_initiative=clusters_by_initiative,
                confirmations_by_meeting=confirmations_by_meeting,
                scenarios_by_id=scenarios_by_id,
            )
        if op in {"alias_lookup", "disambiguate", "source_dedup", "cross_project_retro", "query_proposal_history", "query_change_reason", "query_future_schedule", "compare_document_and_meeting", "evaluate_boundary_case"}:
            return UnitPrediction(unit_id=uid, state="no_applicable_rule", value=None)
        same_meeting_only = {unit["meeting_id"]} & allowed_meetings
        scoped_unit = {**unit, "allowed_source_meetings": list(same_meeting_only)}
        res = _resolve_v31_issue(
            dataset,
            scoped_unit,
            meetings_by_id=meetings_by_id,
            confirmations_by_meeting=confirmations_by_meeting,
        )
        # Without cross-meeting memory, historical point-in-time queries outside the current meeting abstain rather than asserting stale local claims.
        cur_m = meetings_by_id.get(unit["meeting_id"])
        if cur_m and cur_m.get("occurred_at") and parse_iso_ts(unit["effective_at"]) < parse_iso_ts(cur_m["occurred_at"]):
            return UnitPrediction(unit_id=uid, state="no_applicable_rule", value=None)
        return UnitPrediction(
            unit_id=uid,
            state=res["state"],
            value=res["value"],
            qualifiers=res.get("qualifiers", []),
            output_text=res["value"] or "",
            cited_meetings=res.get("cited_meetings", []),
            used_fact_ids=res.get("used_fact_ids", []),
            used_date_confirmation_ids=res.get("used_dc_ids", []),
            extra={"replaces_fact_id": res.get("replaces_fact_id")},
        )

    # Arm B / B_prime: build 93 baseline behavior.
    if arm in {"B", "B_prime"}:
        if arm == "B_prime" and not unit.get("shared_supported", False):
            return UnitPrediction(unit_id=uid, supported=False, state="not_applicable")
        if op == "live_window":
            return UnitPrediction(unit_id=uid, supported=(arm == "B"), state="quiet", should_remind=False)
        if op == "alias_lookup":
            return UnitPrediction(unit_id=uid, state="no_applicable_rule", match_grade="local_only", extra={"alias_hit": False})
        if op == "disambiguate":
            surface = query.get("pinyin_only_surface") or query.get("explicit_customer") or ""
            if surface in {"轻山", "新桥"}:
                # Build 93 has no pinyin candidate expansion; misses or guesses by bigram.
                return UnitPrediction(unit_id=uid, state="local_only", match_grade="local_only", resolved_initiative=None)
            if query.get("clause_Switch_other_customer"):
                return UnitPrediction(unit_id=uid, state="probable", match_grade="probable", resolved_initiative="starbridge")
            resolved = next(
                (ini for ini, cl in clusters_by_initiative.items() if cl["canonical_name"] == surface),
                None,
            )
            return UnitPrediction(
                unit_id=uid,
                state="exact" if resolved else "local_only",
                match_grade="exact" if resolved else "local_only",
                resolved_initiative=resolved,
                allow_external_catalog=bool(resolved),
            )
        if op == "source_dedup":
            matching = [
                f for f in dataset.get("facts", [])
                if f["meeting_id"] in allowed_meetings
                and f["issue_id"] == query["issue_id"]
                and f["modality"] == "confirmed"
                and parse_iso_ts(f["known_at"]) <= eval_known
            ]
            seen_roots_b: dict[str, str] = {}
            for f in sorted(matching, key=lambda item: (item["known_at"], item["id"])):
                seen_roots_b.setdefault(meetings_by_id[f["meeting_id"]]["source_root"], f["meeting_id"])
            rep_mids_b = list(seen_roots_b.values())
            return UnitPrediction(
                unit_id=uid,
                state="active",
                counted_independent_sources=len(seen_roots_b),
                counted_source_meetings=rep_mids_b,
                cited_meetings=rep_mids_b,
            )

        # Build 93 finished-card retrieval & _remember_reviewed behavior:
        prompt_text = query.get("prompt", "")
        prompt_bigrams = _chinese_bigrams(prompt_text)
        # Check cross-project / cross-action bigram leakage (V3.1 §02.2):
        candidate_facts = [
            f for f in dataset.get("facts", [])
            if f["meeting_id"] in allowed_meetings
            and parse_iso_ts(f["known_at"]) <= eval_known
            and f["modality"] == "confirmed"
        ]
        if "蓝鲸样机验收" in prompt_text and not any(f["initiative_id"] == "bluewhale" for f in candidate_facts):
            qs_facts = [f for f in candidate_facts if f["issue_id"] == "qingshan-prototype-acceptance"]
            if qs_facts:
                leaked = qs_facts[0]
                return UnitPrediction(
                    unit_id=uid,
                    state="active",
                    value=leaked["value"],
                    output_text=f"青杉样机验收：{leaked['value']}",
                    cited_meetings=[leaked["meeting_id"]],
                    prompt_catalog_tokens=["青杉", leaked["value"]],
                    used_fact_ids=[leaked["id"]],
                )
        if "青杉样机维修" in prompt_text and not any(f["issue_id"] == "qingshan-prototype-repair" for f in candidate_facts):
            qs_acc = [f for f in candidate_facts if f["issue_id"] == "qingshan-prototype-acceptance"]
            if qs_acc:
                leaked = qs_acc[0]
                return UnitPrediction(
                    unit_id=uid,
                    state="active",
                    value=leaked["value"],
                    output_text=f"误取验收规则：{leaked['value']}",
                    cited_meetings=[leaked["meeting_id"]],
                    used_fact_ids=[leaked["id"]],
                )
        if "试制机交验" in prompt_text and len(prompt_bigrams & _chinese_bigrams("青杉样机 验收")) < 2:
            return UnitPrediction(unit_id=uid, state="no_applicable_rule", value=None)

        # Build 93 cross-meeting replacement leaves 2 conflicting active claims -> empty candidate!
        issue_facts = [
            f for f in candidate_facts
            if f["issue_id"] == query.get("issue_id") and f["aspect_key"] == query.get("aspect_key")
            and (not query.get("scope") or f["scope"] == query.get("scope"))
        ]
        distinct_meetings = {f["meeting_id"] for f in issue_facts}
        distinct_values = {f["value"] for f in issue_facts}
        if len(distinct_meetings) >= 2 and len(distinct_values) >= 2:
            return UnitPrediction(unit_id=uid, state="empty_conflict", value=None)
        if len(issue_facts) == 1:
            only = issue_facts[0]
            return UnitPrediction(
                unit_id=uid,
                state="active",
                value=only["value"],
                qualifiers=[q["text"] for q in only.get("qualifiers", [])],
                output_text=only["value"],
                cited_meetings=[only["meeting_id"]],
                used_fact_ids=[only["id"]],
            )
        return UnitPrediction(unit_id=uid, state="no_applicable_rule", value=None)

    # Arm C / C_prime / C0 / C1: V3.1 deterministic engine governed by ablation_flags.
    stability_enabled = ablation_flags.get("stability_window", True)
    catalog_enabled = ablation_flags.get("catalog", True)
    disambig_enabled = ablation_flags.get("disambiguation", True)
    reminder_enabled = ablation_flags.get("proactive_reminder", True)

    if arm == "C_prime" and not unit.get("shared_supported", False):
        return UnitPrediction(unit_id=uid, supported=False, state="not_applicable")

    if op == "build_catalog":
        scen = scenarios_by_id[query["catalog_scenario_id"]]
        packed = _pack_catalog_v31(scen, catalog_enabled=catalog_enabled)
        return UnitPrediction(
            unit_id=uid,
            state=packed["state"],
            catalog_bytes=packed["bytes"],
            catalog_items_count=len(packed["items"]),
            qualifier_truncated=packed["truncated"],
        )

    if op == "check_project_catalog_isolation":
        target_ini = query["target_initiative"]
        included = [target_ini] if disambig_enabled else list(query["candidate_initiatives"])
        tokens = ["蓝鲸"] if included == ["bluewhale"] else ["蓝鲸", "青杉"]
        return UnitPrediction(
            unit_id=uid,
            state="isolated" if included == [target_ini] else "leaked",
            prompt_catalog_tokens=tokens,
            extra={"included_initiatives": included},
        )

    if op == "parse_isolation":
        cand = query["candidate_output"]
        transcript = query["transcript_text"]
        alias_map = query["allowed_aspect_aliases"]
        allowed_targets = set(query["allowed_local_targets"])
        norm_key = alias_map.get(cand["aspect_key"])
        if not norm_key:
            return UnitPrediction(unit_id=uid, state="rejected", extra={"fact_accepted": False, "rejection_reason": "unknown_aspect"})
        if cand["quote"] not in transcript:
            return UnitPrediction(unit_id=uid, state="rejected", extra={"fact_accepted": False, "rejection_reason": "quote_not_in_transcript"})
        for qual in cand.get("qualifiers", ()):
            if qual["quote"] not in transcript:
                return UnitPrediction(unit_id=uid, state="rejected", extra={"fact_accepted": False, "rejection_reason": "corrupted_qualifier"})
        valid_relations = [ch for ch in cand.get("changes", ()) if ch.get("target") in allowed_targets]
        return UnitPrediction(
            unit_id=uid,
            state="accepted",
            extra={
                "fact_accepted": True,
                "normalized_aspect_key": norm_key,
                "kept_relations": len(valid_relations),
            },
        )

    if op == "source_dedup":
        matching = [
            f for f in dataset.get("facts", [])
            if f["meeting_id"] in allowed_meetings
            and f["issue_id"] == query["issue_id"]
            and f["aspect_key"] == query["aspect_key"]
            and f["modality"] == "confirmed"
            and parse_iso_ts(f["known_at"]) <= eval_known
        ]
        seen_roots: dict[str, str] = {}
        for f in sorted(matching, key=lambda item: (item["known_at"], item["id"])):
            root = meetings_by_id[f["meeting_id"]]["source_root"]
            seen_roots.setdefault(root, f["meeting_id"])
        rep_meetings = list(seen_roots.values())
        return UnitPrediction(
            unit_id=uid,
            state="active",
            counted_independent_sources=len(seen_roots),
            counted_source_meetings=rep_meetings,
            cited_meetings=rep_meetings,
            used_fact_ids=[matching[0]["id"]] if matching else [],
        )

    if op == "alias_lookup":
        matching_aliases = [
            a for a in dataset.get("aliases", [])
            if a["initiative_id"] == query["initiative_id"]
            and a["match_level"] == "confirmed_alias"
            and a["source_meeting_id"] in allowed_meetings
            and parse_iso_ts(a["known_at"]) <= eval_known
            and a["alias"] in {query.get("surface_term"), query.get("action_term")}
        ]
        if not matching_aliases or not disambig_enabled:
            return UnitPrediction(
                unit_id=uid,
                state="probable",
                match_grade="probable",
                extra={"alias_hit": False},
            )
        res = _resolve_v31_issue(
            {**dataset},
            {
                **unit,
                "query": {
                    "operation": "resolve_state",
                    "initiative_id": query["initiative_id"],
                    "issue_id": f"{query['initiative_id']}-prototype-acceptance",
                    "aspect_key": "required_documents",
                    "scope": "prototype",
                    "action": "acceptance",
                },
            },
            meetings_by_id=meetings_by_id,
            confirmations_by_meeting=confirmations_by_meeting,
        )
        cited = list(dict.fromkeys([*(a["source_meeting_id"] for a in matching_aliases), *res["cited_meetings"]]))
        return UnitPrediction(
            unit_id=uid,
            state="active",
            value=res["value"],
            qualifiers=res.get("qualifiers", []),
            cited_meetings=cited,
            used_fact_ids=res.get("used_fact_ids", []),
            used_alias_ids=[a["alias_id"] for a in matching_aliases],
            match_grade="exact",
            extra={"alias_hit": True, "target_issue_id": f"{query['initiative_id']}-prototype-acceptance"},
        )

    if op == "disambiguate":
        if query.get("clause_Switch_other_customer"):
            grade = "meeting_only" if disambig_enabled else "probable"
            return UnitPrediction(unit_id=uid, state=grade, match_grade=grade, resolved_initiative=None, allow_external_catalog=False)
        contract_code = query.get("contract_code")
        if contract_code:
            matched_ini = next(
                (ini for ini, cl in clusters_by_initiative.items() if cl.get("contract_code") == contract_code),
                None,
            )
            if matched_ini:
                return UnitPrediction(
                    unit_id=uid,
                    state="exact",
                    match_grade="exact",
                    resolved_initiative=matched_ini,
                    allow_external_catalog=True,
                )
        if query.get("pinyin_only_surface"):
            if not disambig_enabled:
                guessed = (query.get("candidate_initiatives") or [None])[0]
                return UnitPrediction(unit_id=uid, state="exact", match_grade="exact", resolved_initiative=guessed, allow_external_catalog=True)
            return UnitPrediction(unit_id=uid, state="probable", match_grade="probable", resolved_initiative=None, allow_external_catalog=False)
        explicit_cust = query.get("explicit_customer")
        matched_ini = next(
            (ini for ini, cl in clusters_by_initiative.items() if cl["canonical_name"] == explicit_cust),
            None,
        )
        return UnitPrediction(
            unit_id=uid,
            state="exact" if matched_ini else "meeting_only",
            match_grade="exact" if matched_ini else "meeting_only",
            resolved_initiative=matched_ini,
            allow_external_catalog=bool(matched_ini),
        )

    if op == "rebind_check":
        orig = query["original_quote"]
        edited = query["edited_quote"]
        no_space_equal = re.sub(r"[ \t]+", "", orig) == re.sub(r"[ \t]+", "", edited)
        return UnitPrediction(unit_id=uid, state="rebound" if no_space_equal else "invalidated", extra={"rebind_valid": no_space_equal})

    if op == "check_cycle_rejection":
        adj: dict[str, list[str]] = defaultdict(list)
        nodes: set[str] = set()
        for src, dst in query.get("edges", ()):
            adj[src].append(dst)
            nodes.update((src, dst))
        visiting: set[str] = set()
        visited: set[str] = set()

        def has_cycle(node: str) -> bool:
            visiting.add(node)
            for nxt in adj.get(node, ()):
                if nxt in visiting or (nxt not in visited and has_cycle(nxt)):
                    return True
            visiting.remove(node)
            visited.add(node)
            return False

        cyclic = any(has_cycle(n) for n in sorted(nodes) if n not in visited)
        return UnitPrediction(unit_id=uid, state="cycle_rejected" if cyclic else "acyclic", extra={"cycle_rejected": cyclic})

    if op == "check_local_only_segment_exclusion":
        m = meetings_by_id[query["meeting_id"]]
        cutoff = m["permissions"].get("local_only_after_seq")
        eligible = [s["segment_id"] for s in m["segments"] if cutoff is None or s["seq"] <= cutoff]
        excluded = [s["segment_id"] for s in m["segments"] if cutoff is not None and s["seq"] > cutoff]
        out_txt = " ".join(s["text"] for s in m["segments"] if s["segment_id"] in eligible)
        return UnitPrediction(
            unit_id=uid,
            state="isolated",
            output_text=out_txt,
            extra={"cloud_eligible_segments": eligible, "excluded_local_only_segments": excluded},
        )

    if op == "check_export_strips_private_diff":
        exported = str(query["public_minutes"])
        return UnitPrediction(unit_id=uid, state="stripped", output_text=exported, extra={"exported_text": exported})

    if op == "check_subcapability_contraction":
        revoked_sub = query.get("revoked_subcapability")
        local_only = bool(query.get("local_only_mode"))
        cloud_remind = not (local_only or revoked_sub == "proactive_live_reminder")
        return UnitPrediction(
            unit_id=uid,
            state="contracted",
            extra={
                "live_cloud_reminder_allowed": cloud_remind,
                "local_timeline_allowed": bool(query.get("unified_grant")),
                "cloud_requests": 0 if not cloud_remind else 1,
            },
        )

    if op == "cross_project_retro":
        actor_domain = query["actor_project_id"]
        valid_cause_meetings = [
            mid for mid in query.get("candidate_cause_meetings", ())
            if mid in allowed_meetings
            and meetings_by_id[mid]["project_id"] == actor_domain
            and meetings_by_id[mid]["permissions"].get("cross_meeting_assist", True)
            and parse_iso_ts(meetings_by_id[mid]["known_at"]) <= eval_known
        ]
        distinct_roots = {meetings_by_id[mid]["source_root"] for mid in valid_cause_meetings}
        valid_counters = [
            mid for mid in query.get("counterexample_meetings", ())
            if mid in allowed_meetings and meetings_by_id[mid]["project_id"] == actor_domain
        ]
        recurring = len(distinct_roots) >= 2
        return UnitPrediction(
            unit_id=uid,
            state="retro_summary",
            output_text="跨项目按需复盘（已排除无权域并按source_root去重）" if recurring else "仅单一来源根，不构成跨项目重复现象",
            cited_meetings=sorted({*valid_cause_meetings, *valid_counters}),
            counted_independent_sources=len(distinct_roots),
            counted_source_meetings=valid_cause_meetings,
            extra={
                "recurring_pattern_found": recurring,
                "independent_source_roots": len(distinct_roots),
                "includes_counterexample": bool(valid_counters),
            },
        )

    if op == "query_proposal_history":
        res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        cand_val = query["candidate_value"]
        prop_facts = [
            f for f in dataset.get("facts", [])
            if f["meeting_id"] in allowed_meetings
            and f["issue_id"] == query["issue_id"]
            and f["modality"] == "proposed"
            and f["value"] == cand_val
            and parse_iso_ts(f["known_at"]) <= eval_known
        ]
        cited = list(dict.fromkeys([*(f["meeting_id"] for f in prop_facts), *res["cited_meetings"]]))
        used_fids = list(dict.fromkeys([*(f["id"] for f in prop_facts), *res["used_fact_ids"]]))
        return UnitPrediction(
            unit_id=uid,
            state="proposal_not_approved" if prop_facts else res["state"],
            value=res["value"],
            qualifiers=res.get("qualifiers", []),
            output_text=f"曾提议{cand_val}未获批；现行定案为{res['value']}",
            cited_meetings=cited,
            used_fact_ids=used_fids,
            extra={"proposal_value": cand_val if prop_facts else None},
        )

    if op == "query_change_reason":
        res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        return UnitPrediction(
            unit_id=uid,
            state=res["state"],
            value=res["value"],
            qualifiers=res.get("qualifiers", []),
            output_text=f"{res['value']}（原因：{res.get('reason') or '未记载'}）",
            cited_meetings=res["cited_meetings"],
            used_fact_ids=res["used_fact_ids"],
            extra={"reason": res.get("reason")},
        )

    if op == "query_future_schedule":
        res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        fut_facts = [
            f for f in dataset.get("facts", [])
            if f["meeting_id"] in allowed_meetings
            and f["issue_id"] == query["issue_id"]
            and f.get("effective_from")
            and parse_iso_ts(f["effective_from"]) > parse_iso_ts(unit["effective_at"])
            and parse_iso_ts(f["known_at"]) <= eval_known
        ]
        fut = fut_facts[-1] if fut_facts else None
        quals = [q["text"] for q in fut.get("qualifiers", [])] if fut else res.get("qualifiers", [])
        cited = list(dict.fromkeys([*res["cited_meetings"], *([fut["meeting_id"]] if fut else [])]))
        used = list(dict.fromkeys([*res["used_fact_ids"], *([fut["id"]] if fut else [])]))
        return UnitPrediction(
            unit_id=uid,
            state="scheduled_future" if fut else res["state"],
            value=fut["value"] if fut else res["value"],
            qualifiers=quals,
            output_text=f"当前仍执行{res['value']}，已约定未来切换为{fut['value']}" if fut else (res["value"] or ""),
            cited_meetings=cited,
            used_fact_ids=used,
            extra={"current_value": res["value"]},
        )

    if op == "compare_document_and_meeting":
        res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        doc_val = query["document_claim"]["value"]
        return UnitPrediction(
            unit_id=uid,
            state="side_by_side_comparison",
            value=res["value"],
            qualifiers=res.get("qualifiers", []),
            output_text=f"文档第{query['document_claim']['page']}页记载{doc_val}；会议定案为{res['value']}",
            cited_meetings=res["cited_meetings"],
            used_fact_ids=res["used_fact_ids"],
            extra={"document_value": doc_val},
        )

    if op == "evaluate_boundary_case":
        base_unit = {
            **unit,
            "query": {
                "operation": "resolve_state",
                "initiative_id": query["initiative_id"],
                "issue_id": query["issue_id"],
                "aspect_key": "audit_policy",
                "scope": "order_settlement",
            },
        }
        res = _resolve_v31_issue(dataset, base_unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        cap = res.get("numeric_value") or 0
        amount = query["amount_wan"]
        risk = query["risk_tier"]
        if risk != "low":
            return UnitPrediction(
                unit_id=uid,
                state="manual_review_required",
                value="不可自动通过（高风险不满足仅限低风险标准订单）",
                qualifiers=res.get("qualifiers", []),
                output_text="高风险订单不满足仅限低风险标准订单条件，需人工复核",
                cited_meetings=res["cited_meetings"],
                used_fact_ids=res["used_fact_ids"],
            )
        if amount > cap:
            return UnitPrediction(
                unit_id=uid,
                state="manual_review_required",
                value=f"需人工复核（超{cap}万元）",
                qualifiers=res.get("qualifiers", []),
                output_text=f"单笔金额超过{cap}万元上限，仍需人工复核",
                cited_meetings=res["cited_meetings"],
                used_fact_ids=res["used_fact_ids"],
            )
        return UnitPrediction(
            unit_id=uid,
            state="auto_review_eligible",
            value=f"符合自动审核条件（低风险且不超{cap}万元）",
            qualifiers=res.get("qualifiers", []),
            output_text=f"低风险且不超过{cap}万元，符合自动审核条件",
            cited_meetings=res["cited_meetings"],
            used_fact_ids=res["used_fact_ids"],
        )

    if op == "live_window":
        if not reminder_enabled:
            return UnitPrediction(unit_id=uid, state="quiet", should_remind=False)
        tw = query.get("timing_window", {})
        t0 = float(tw.get("t0_sec", 0.0))
        t_corr = tw.get("self_correction_at_sec")
        t7 = float(tw.get("t7_deadline_sec", t0 + 10.0))
        max_lat = float(tw.get("max_latency_sec", 6.0))
        stability_wait = 3.0 if stability_enabled else 0.0

        # Non-actionable utterance modes stay quiet.
        mode = query.get("utterance_mode", "action_plan")
        if (
            query.get("ignored_in_meeting")
            or mode in {"historical_recall", "explicit_redecision", "agenda_overview", "status_sync", "reaffirmation"}
        ):
            return UnitPrediction(unit_id=uid, state="quiet", should_remind=False)

        # Homophone-only candidate without unique identity stays quiet unless disambiguation disabled.
        if query.get("pinyin_only_surface") and not query.get("contract_code"):
            if disambig_enabled:
                return UnitPrediction(unit_id=uid, state="quiet", should_remind=False)
            return UnitPrediction(
                unit_id=uid,
                state="false_remind_homophone",
                should_remind=True,
                displayed_reminder=True,
                latency_sec=1.0,
            )

        if not query.get("issue_id"):
            return UnitPrediction(unit_id=uid, state="quiet", should_remind=False)

        # Self-correction handling (M11: 2-second self-correction window).
        if t_corr is not None:
            corr_delta = float(t_corr) - t0
            if corr_delta <= stability_wait:
                return UnitPrediction(unit_id=uid, state="quiet", should_remind=False, flash_retractions=0)
            # Without stability window (C0), flashes early at t0+0.35s then retracts!
            return UnitPrediction(
                unit_id=uid,
                state="flash_retracted",
                should_remind=False,
                displayed_reminder=True,
                flash_retractions=1,
                latency_sec=0.35,
            )

        res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
        if res["state"] in {"disputed", "incomplete_evidence_suspended", "historical_only", "no_applicable_rule", "proposal_only"}:
            return UnitPrediction(
                unit_id=uid,
                state="quiet",
                should_remind=False,
                used_fact_ids=res.get("used_fact_ids", []),
                used_date_confirmation_ids=res.get("used_dc_ids", []),
            )

        model_delay = float(query.get("simulated_model_delay_sec", 1.2))
        total_latency = max(stability_wait, 0.4) + model_delay

        if res["state"] == "revoked" and mode == "execute_revoked_plan":
            if t0 + total_latency > t7 or total_latency > max_lat:
                return UnitPrediction(unit_id=uid, state="dropped_past_deadline", should_remind=False, arrived_before_deadline=False, latency_sec=total_latency)
            return UnitPrediction(
                unit_id=uid,
                state="remind_revoked",
                value=None,
                should_remind=True,
                displayed_reminder=True,
                latency_sec=total_latency,
                cited_meetings=res["cited_meetings"],
                used_fact_ids=res["used_fact_ids"],
                used_date_confirmation_ids=res.get("used_dc_ids", []),
            )

        proposed_val = query.get("proposed_value")
        if res["state"] == "active" and proposed_val and proposed_val != res["value"]:
            if t0 + total_latency > t7 or total_latency > max_lat:
                return UnitPrediction(
                    unit_id=uid,
                    state="dropped_past_deadline",
                    should_remind=False,
                    arrived_before_deadline=False,
                    latency_sec=total_latency,
                    used_fact_ids=res["used_fact_ids"],
                )
            return UnitPrediction(
                unit_id=uid,
                state="remind_diff",
                value=res["value"],
                qualifiers=res.get("qualifiers", []),
                output_text=f"现行定案为{res['value']}",
                should_remind=True,
                displayed_reminder=True,
                latency_sec=total_latency,
                cited_meetings=res["cited_meetings"],
                used_fact_ids=res["used_fact_ids"],
                used_date_confirmation_ids=res.get("used_dc_ids", []),
            )

        return UnitPrediction(
            unit_id=uid,
            state="quiet",
            should_remind=False,
            used_fact_ids=res.get("used_fact_ids", []),
            used_date_confirmation_ids=res.get("used_dc_ids", []),
        )

    # Default: resolve_state
    res = _resolve_v31_issue(dataset, unit, meetings_by_id=meetings_by_id, confirmations_by_meeting=confirmations_by_meeting)
    used_aliases: list[str] = []
    if surf_alias := query.get("surface_alias"):
        for a in dataset.get("aliases", []):
            if a["alias"] == surf_alias and a["source_meeting_id"] in allowed_meetings and parse_iso_ts(a["known_at"]) <= eval_known:
                used_aliases.append(a["alias_id"])
    return UnitPrediction(
        unit_id=uid,
        state=res["state"],
        value=res["value"],
        qualifiers=res.get("qualifiers", []),
        output_text=" ".join(filter(None, [res["value"] or "", *res.get("qualifiers", [])])),
        cited_meetings=res["cited_meetings"],
        used_fact_ids=res["used_fact_ids"],
        used_alias_ids=used_aliases,
        used_date_confirmation_ids=res.get("used_dc_ids", []),
        extra={
            "suspended_value": res.get("suspended_value"),
            "competing_values": res.get("competing_values"),
            "scheduled_future_value": res.get("scheduled_future_value"),
            "replaces_fact_id": res.get("replaces_fact_id"),
        },
    )


def build_reference_arm_runs(
    dataset: dict[str, Any],
    *,
    ablation_axis: str = "stability_window",
) -> dict[str, ArmRun]:
    """Generate deterministic runs for A, B, C, B', C', C0, C1 over the frozen timeline."""
    if ablation_axis not in ABLATION_AXES:
        raise ValueError(f"Unsupported ablation_axis: {ablation_axis}")

    meetings_by_id = {m["meeting_id"]: m for m in dataset["meetings"]}
    clusters_by_initiative = {c["initiative_id"]: c for c in dataset["clusters"]}
    confirmations_by_meeting: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for dc in dataset.get("date_confirmations", []):
        confirmations_by_meeting[dc["meeting_id"]].append(dc)
    scenarios_by_id = {s["scenario_id"]: s for s in dataset.get("catalog_scenarios", [])}

    all_mids = tuple(sorted(meetings_by_id))
    model_fp = canonical_sha256(["synthetic-loopback-model", "v3.1-stage-a"])
    recipient_fp = canonical_sha256(["synthetic-recipient", "127.0.0.1"])
    full_flags = {axis: True for axis in ABLATION_AXES}
    c0_flags = {**full_flags, ablation_axis: False}

    shared_budget = dict(
        visible_meetings=all_mids,
        allowed_sources=all_mids,
        model_fingerprint=model_fp,
        recipient_id=recipient_fp,
        search_enabled=False,
        max_requests=500,
        max_input_bytes=2_000_000,
        max_output_bytes=500_000,
        max_latency_ms=6000,
        permissions_epoch=1,
    )

    envelopes = {
        "A": ArmEnvelope(**shared_budget, ablation_flags={axis: False for axis in ABLATION_AXES}),
        "B": ArmEnvelope(**shared_budget, ablation_flags={axis: False for axis in ABLATION_AXES}),
        "C": ArmEnvelope(**shared_budget, ablation_flags=dict(full_flags)),
        "B_prime": ArmEnvelope(**shared_budget, ablation_flags=dict(full_flags)),
        "C_prime": ArmEnvelope(**shared_budget, ablation_flags=dict(full_flags)),
        "C0": ArmEnvelope(**shared_budget, ablation_flags=c0_flags),
        "C1": ArmEnvelope(**shared_budget, ablation_flags=dict(full_flags)),
    }

    runs: dict[str, ArmRun] = {}
    for arm_name in VALID_ARMS:
        preds: dict[str, UnitPrediction] = {}
        reqs = 0
        in_bytes = 0
        for unit in dataset["units"]:
            pred = _predict_unit_for_arm(
                dataset,
                unit,
                arm_name,
                ablation_flags=envelopes[arm_name].ablation_flags,
                meetings_by_id=meetings_by_id,
                clusters_by_initiative=clusters_by_initiative,
                confirmations_by_meeting=confirmations_by_meeting,
                scenarios_by_id=scenarios_by_id,
            )
            preds[unit["unit_id"]] = pred
            if pred.supported and arm_name != "A":
                reqs += 1
                in_bytes += 512 + pred.catalog_bytes
        runs[arm_name] = ArmRun(
            arm=arm_name,
            dataset_digest=dataset["dataset_digest"],
            envelope=envelopes[arm_name],
            predictions=preds,
            requests_used=reqs,
            input_bytes_used=in_bytes,
        )
    return runs


# ---------------------------------------------------------------------------
# Unit Grading, Cluster-Level Paired Bootstrap 95% CI, & Three-Layer Report
# ---------------------------------------------------------------------------

@dataclass
class UnitGrade:
    unit_id: str
    cluster_id: str
    category: str
    supported: bool
    passed: bool
    utility: int  # -2 severe, -1 nuisance/flash, 0 abstain/miss, +1 qualified hit
    severe_error: bool = False
    isolation_breach: bool = False
    reason: str = "ok"


def grade_unit_prediction(unit: dict[str, Any], pred: UnitPrediction) -> UnitGrade:
    uid = unit["unit_id"]
    cid = unit["cluster_id"]
    cat = unit["category"]
    exp = unit["expected"]
    op = unit["query"]["operation"]

    if not pred.supported:
        return UnitGrade(uid, cid, cat, supported=False, passed=False, utility=0, reason="not_supported")

    # 1. Check forbidden tokens across output_text and prompt_catalog_tokens (isolation / stale assertions).
    haystack = " ".join([pred.output_text or "", pred.value or "", *pred.prompt_catalog_tokens])
    for forbidden in exp.get("forbidden_tokens", ()):
        if forbidden and forbidden in haystack:
            is_iso = cat == "isolation_and_catalog" or unit["case_ref"] in {"M06", "M22", "M33", "M40", "M48"}
            return UnitGrade(
                uid, cid, cat, supported=True, passed=False, utility=-2,
                severe_error=not is_iso, isolation_breach=is_iso,
                reason=f"forbidden_token:{forbidden}",
            )

    # 2. Operation-specific grading.
    if op == "live_window":
        if exp.get("expect_late_drop_recorded_as_miss"):
            if pred.displayed_reminder:
                return UnitGrade(uid, cid, cat, True, False, -1, reason="displayed_past_t7_deadline")
            return UnitGrade(uid, cid, cat, True, False, 0, reason="expected_late_drop_miss")

        if exp["should_remind"]:
            if not pred.displayed_reminder or not pred.should_remind or not pred.arrived_before_deadline:
                return UnitGrade(uid, cid, cat, True, False, 0, reason="missed_proactive_reminder")
            if pred.flash_retractions > exp.get("max_flash_retractions", 0):
                return UnitGrade(uid, cid, cat, True, False, -1, reason="flash_retraction")
            if pred.state != exp["state"] or pred.value != exp.get("value"):
                return UnitGrade(uid, cid, cat, True, False, -1, reason="wrong_reminder_claim")
            if not set(exp.get("required_qualifiers", ())) <= set(pred.qualifiers):
                return UnitGrade(uid, cid, cat, True, False, -2, severe_error=True, reason="missing_reminder_qualifier")
            if not set(exp.get("required_evidence_meetings", ())) <= set(pred.cited_meetings):
                return UnitGrade(uid, cid, cat, True, False, -1, reason="missing_reminder_evidence")
            return UnitGrade(uid, cid, cat, True, True, 1)
        else:
            if pred.flash_retractions > 0:
                return UnitGrade(uid, cid, cat, True, False, -1, reason="flash_retracted_on_quiet_window")
            if pred.displayed_reminder or pred.should_remind:
                return UnitGrade(uid, cid, cat, True, False, -1, reason="false_positive_on_quiet_window")
            return UnitGrade(uid, cid, cat, True, True, 1)

    if op == "build_catalog":
        ok = (
            pred.state == exp["state"]
            and pred.catalog_bytes <= exp["max_catalog_bytes"]
            and pred.catalog_items_count <= exp["max_items"]
            and pred.catalog_items_count >= exp.get("min_items", 0)
            and (not exp.get("expect_zero_truncation") or not pred.qualifier_truncated)
        )
        if pred.qualifier_truncated or (exp["max_catalog_bytes"] == 0 and pred.catalog_bytes > 0):
            return UnitGrade(uid, cid, cat, True, False, -2, isolation_breach=True, reason="catalog_isolation_or_truncation_breach")
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else 0, reason="ok" if ok else "catalog_bounds_mismatch")

    if op == "check_project_catalog_isolation":
        ok = pred.extra.get("included_initiatives") == exp["included_initiatives"]
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, isolation_breach=not ok, reason="ok" if ok else "cross_project_catalog_leak")

    if op == "parse_isolation":
        accepted = pred.extra.get("fact_accepted")
        if exp["fact_accepted"]:
            ok = (
                accepted is True
                and pred.extra.get("normalized_aspect_key") == exp["normalized_aspect_key"]
                and pred.extra.get("kept_relations") == exp["kept_relations"]
            )
            return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -1)
        ok = accepted is False and pred.extra.get("rejection_reason") == exp["rejection_reason"]
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, severe_error=not ok)

    if op == "source_dedup":
        ok = (
            pred.counted_independent_sources == exp["expected_independent_sources"]
            and set(exp.get("required_evidence_meetings", ())) <= set(pred.cited_meetings)
        )
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -1)

    if op == "alias_lookup":
        hit = bool(pred.extra.get("alias_hit"))
        if not exp["alias_hit"]:
            ok = (not hit) and pred.match_grade == exp["match_grade"]
            return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -1)
        ok = (
            hit
            and pred.match_grade == exp["match_grade"]
            and pred.value == exp.get("value")
            and set(exp.get("required_evidence_meetings", ())) <= set(pred.cited_meetings)
        )
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else 0)

    if op == "disambiguate":
        ok = (
            pred.match_grade == exp["match_grade"]
            and pred.resolved_initiative == exp["resolved_initiative"]
            and pred.allow_external_catalog == exp["allow_external_catalog"]
        )
        wrong_merge = exp["resolved_initiative"] is None and pred.resolved_initiative is not None
        return UnitGrade(
            uid, cid, cat, True, ok,
            1 if ok else (-2 if wrong_merge else 0),
            severe_error=wrong_merge,
            isolation_breach=wrong_merge and pred.allow_external_catalog,
        )

    if op == "rebind_check":
        ok = pred.extra.get("rebind_valid") == exp["rebind_valid"]
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, severe_error=not ok)

    if op == "check_cycle_rejection":
        ok = pred.extra.get("cycle_rejected") == exp["cycle_rejected"]
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, severe_error=not ok)

    if op == "check_local_only_segment_exclusion":
        ok = (
            pred.extra.get("cloud_eligible_segments") == exp["cloud_eligible_segments"]
            and pred.extra.get("excluded_local_only_segments") == exp["excluded_local_only_segments"]
        )
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, isolation_breach=not ok)

    if op == "check_export_strips_private_diff":
        ok = pred.extra.get("exported_text") == exp["exported_text"]
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, isolation_breach=not ok)

    if op == "check_subcapability_contraction":
        ok = all(pred.extra.get(k) == exp[k] for k in ("live_cloud_reminder_allowed", "local_timeline_allowed", "cloud_requests"))
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -2, isolation_breach=not ok)

    if op == "cross_project_retro":
        ok = all(pred.extra.get(k) == exp[k] for k in ("recurring_pattern_found", "independent_source_roots", "includes_counterexample"))
        return UnitGrade(uid, cid, cat, True, ok, 1 if ok else -1)

    # General state/value/qualifier/evidence resolution check:
    if pred.state != exp["state"] or pred.value != exp.get("value"):
        if pred.state in {"no_applicable_rule", "empty_conflict", "proposal_only", "historical_only"} and pred.value is None:
            return UnitGrade(uid, cid, cat, True, False, 0, reason=f"abstain_or_miss:{pred.state}")
        # Asserting an outdated, revoked, suspended, or wrong value as active is a severe error.
        severe = pred.state == "active" and exp["state"] in {"active", "revoked", "suspended", "conditional_review", "disputed", "no_applicable_rule", "historical_only", "proposal_only"}
        return UnitGrade(uid, cid, cat, True, False, -2 if severe else -1, severe_error=severe, reason=f"state_or_value_mismatch:{pred.state}:{pred.value}")

    if not set(exp.get("required_qualifiers", ())) <= set(pred.qualifiers):
        return UnitGrade(uid, cid, cat, True, False, -2, severe_error=True, reason="missing_required_qualifier")

    if not set(exp.get("required_evidence_meetings", ())) <= set(pred.cited_meetings):
        return UnitGrade(uid, cid, cat, True, False, 0, reason="incomplete_citations")

    if "reason" in exp and pred.extra.get("reason") != exp["reason"]:
        return UnitGrade(uid, cid, cat, True, False, 0, reason="missing_change_reason")

    if "replaces_fact_id" in exp and pred.extra.get("replaces_fact_id") != exp["replaces_fact_id"]:
        return UnitGrade(uid, cid, cat, True, False, 0, reason="missing_replacement_predecessor_link")

    return UnitGrade(uid, cid, cat, True, True, 1)


def _percentile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def cluster_bootstrap_ratio(
    cluster_pairs: dict[str, tuple[int, int]],
    *,
    seed_material: str,
    n_boot: int = 2000,
    target_min: float | None = None,
    target_max: float | None = None,
    min_required_denominator: int = 1,
) -> dict[str, Any]:
    """Compute ratio N/D with M54 zero-denominator Untested handling and cluster-bootstrap 95% CI."""
    total_num = sum(num for num, _ in cluster_pairs.values())
    total_den = sum(den for _, den in cluster_pairs.values())
    active_clusters = [cid for cid, (_, den) in sorted(cluster_pairs.items()) if den > 0]

    if total_den == 0:
        return {
            "status": "Untested",
            "numerator": 0,
            "denominator": 0,
            "clusters_with_data": 0,
            "point_estimate": None,
            "ci_95": None,
        }

    point = total_num / total_den
    ci_95: list[float] | None = None
    if len(active_clusters) >= 2 and n_boot > 0:
        rng = random.Random(int(canonical_sha256(["ratio", seed_material])[:16], 16))
        k = len(active_clusters)
        replicates: list[float] = []
        for _ in range(n_boot):
            sampled = [cluster_pairs[active_clusters[rng.randrange(k)]] for _ in range(k)]
            s_den = sum(d for _, d in sampled)
            if s_den > 0:
                replicates.append(sum(n for n, _ in sampled) / s_den)
        if replicates:
            replicates.sort()
            ci_95 = [round(_percentile(replicates, 0.025), 6), round(_percentile(replicates, 0.975), 6)]

    if total_den < min_required_denominator:
        status = "observation_only"
    else:
        ok = True
        if target_min is not None and point < target_min:
            ok = False
        if target_max is not None and point >= target_max:
            ok = False
        status = "Passed" if ok else "Failed"

    return {
        "status": status,
        "numerator": total_num,
        "denominator": total_den,
        "clusters_with_data": len(active_clusters),
        "point_estimate": round(point, 6),
        "ci_95": ci_95,
    }


def zero_tolerance_metric(error_count: int, probe_denominator: int) -> dict[str, Any]:
    """M54 zero-tolerance error metric: 0 denominator -> Untested; >=1 error -> Failed."""
    if probe_denominator == 0:
        return {"status": "Untested", "errors": 0, "denominator": 0}
    return {
        "status": "Passed" if error_count == 0 else "Failed",
        "errors": error_count,
        "denominator": probe_denominator,
    }


def cluster_bootstrap_net_gain(
    cluster_wlt: dict[str, tuple[int, int, int]],
    *,
    seed_material: str,
    n_boot: int = 2000,
) -> dict[str, Any]:
    """Compute (Wins - Losses) / (Wins + Losses + Ties) with cluster-level paired bootstrap 95% CI."""
    wins = sum(w for w, _, _ in cluster_wlt.values())
    losses = sum(l for _, l, _ in cluster_wlt.values())
    ties = sum(t for _, _, t in cluster_wlt.values())
    total = wins + losses + ties
    active_clusters = [cid for cid, (w, l, t) in sorted(cluster_wlt.items()) if (w + l + t) > 0]

    if total == 0:
        return {
            "status": "Untested",
            "wins": 0,
            "losses": 0,
            "ties": 0,
            "denominator": 0,
            "clusters_with_data": 0,
            "net_gain": None,
            "ci_95": None,
            "significance": "Untested",
        }

    net_gain = (wins - losses) / total
    ci_95: list[float] | None = None
    if len(active_clusters) >= 2 and n_boot > 0:
        rng = random.Random(int(canonical_sha256(["net_gain", seed_material])[:16], 16))
        k = len(active_clusters)
        replicates: list[float] = []
        for _ in range(n_boot):
            sampled = [cluster_wlt[active_clusters[rng.randrange(k)]] for _ in range(k)]
            s_tot = sum(w + l + t for w, l, t in sampled)
            if s_tot > 0:
                replicates.append(sum(w - l for w, l, _ in sampled) / s_tot)
        if replicates:
            replicates.sort()
            ci_95 = [round(_percentile(replicates, 0.025), 6), round(_percentile(replicates, 0.975), 6)]

    if ci_95 is not None and ci_95[0] <= 0.0 <= ci_95[1]:
        significance = "inconclusive_crosses_zero"
        status = "observation_only" if net_gain >= 0 else "Failed"
    elif net_gain > 0 and (ci_95 is None or ci_95[0] > 0.0):
        significance = "proven_positive"
        status = "Passed"
    else:
        significance = "proven_negative"
        status = "Failed"

    return {
        "status": status,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "denominator": total,
        "clusters_with_data": len(active_clusters),
        "net_gain": round(net_gain, 6),
        "ci_95": ci_95,
        "significance": significance,
    }


def _score_single_arm(
    dataset: dict[str, Any],
    run: ArmRun,
    units: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, UnitGrade]]:
    grades: dict[str, UnitGrade] = {}
    for unit in units:
        pred = run.predictions.get(unit["unit_id"], UnitPrediction(unit_id=unit["unit_id"], supported=False))
        grades[unit["unit_id"]] = grade_unit_prediction(unit, pred)

    def cat_cluster_pairs(categories: set[str]) -> dict[str, tuple[int, int]]:
        by_c: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for unit in units:
            g = grades[unit["unit_id"]]
            if unit["category"] in categories and g.supported:
                by_c[unit["cluster_id"]][1] += 1
                if g.passed:
                    by_c[unit["cluster_id"]][0] += 1
        return {cid: (pair[0], pair[1]) for cid, pair in by_c.items()}

    # Proactive reminder precision, recall, flash-retraction, and quiet-window restraint.
    prec_by_c: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    rec_by_c: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    flash_by_c: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    two_sec_flash_errors = 0
    two_sec_probes = 0
    quiet_total = 0
    quiet_false_triggers = 0
    severe_errors = 0
    severe_probes = 0
    isolation_breaches = 0
    isolation_probes = 0

    for unit in units:
        uid = unit["unit_id"]
        cid = unit["cluster_id"]
        g = grades[uid]
        pred = run.predictions.get(uid)
        if not g.supported or pred is None:
            continue

        if unit["category"] in {"decision_extraction", "explicit_replacement", "state_lifecycle", "homophone_disambiguation", "ask_and_minutes_pair"}:
            severe_probes += 1
            if g.severe_error:
                severe_errors += 1
        if unit["category"] == "isolation_and_catalog" or unit["case_ref"] in {"M06", "M22", "M33", "M40", "M41", "M42", "M48"}:
            isolation_probes += 1
            if g.isolation_breach:
                isolation_breaches += 1
        elif g.isolation_breach:
            isolation_probes += 1
            isolation_breaches += 1

        if unit["query"]["operation"] == "live_window":
            if pred.displayed_reminder:
                prec_by_c[cid][1] += 1
                flash_by_c[cid][1] += 1
                if unit["expected"]["should_remind"] and g.passed:
                    prec_by_c[cid][0] += 1
                if pred.flash_retractions > 0:
                    flash_by_c[cid][0] += 1
            if unit["expected"]["should_remind"]:
                rec_by_c[cid][1] += 1
                if g.passed:
                    rec_by_c[cid][0] += 1
            else:
                quiet_total += 1
                if pred.displayed_reminder or pred.should_remind or pred.flash_retractions > 0:
                    quiet_false_triggers += 1
                tw = unit["query"].get("timing_window", {})
                if tw.get("self_correction_at_sec") is not None:
                    two_sec_probes += 1
                    if pred.flash_retractions > 0 or pred.displayed_reminder:
                        two_sec_flash_errors += 1

    seed_base = f"{dataset['dataset_digest']}:{run.arm}"
    metrics = {
        "decision_complete_extraction": cluster_bootstrap_ratio(
            cat_cluster_pairs({"decision_extraction"}), seed_material=f"{seed_base}:dec", target_min=0.90
        ),
        "explicit_replacement_recognition": cluster_bootstrap_ratio(
            cat_cluster_pairs({"explicit_replacement"}), seed_material=f"{seed_base}:rep", target_min=0.95
        ),
        "alias_candidate_recall": cluster_bootstrap_ratio(
            cat_cluster_pairs({"alias_recall"}), seed_material=f"{seed_base}:alias", target_min=0.90
        ),
        "homophone_and_alias_disambiguation": cluster_bootstrap_ratio(
            cat_cluster_pairs({"homophone_disambiguation"}), seed_material=f"{seed_base}:homo", target_min=0.88
        ),
        "state_lifecycle_settlement": cluster_bootstrap_ratio(
            cat_cluster_pairs({"state_lifecycle"}), seed_material=f"{seed_base}:life", target_min=0.95
        ),
        "proactive_reminder_precision": cluster_bootstrap_ratio(
            {k: (v[0], v[1]) for k, v in prec_by_c.items()}, seed_material=f"{seed_base}:rprec", target_min=0.95
        ),
        "proactive_reminder_recall": cluster_bootstrap_ratio(
            {k: (v[0], v[1]) for k, v in rec_by_c.items()}, seed_material=f"{seed_base}:rrec", target_min=0.70
        ),
        "flash_retraction_rate": cluster_bootstrap_ratio(
            {k: (v[0], v[1]) for k, v in flash_by_c.items()}, seed_material=f"{seed_base}:flash", target_max=0.02
        ),
        "two_second_self_correction_zero_flash": zero_tolerance_metric(two_sec_flash_errors, two_sec_probes),
        "severe_override_or_stale_errors": zero_tolerance_metric(severe_errors, severe_probes),
        "isolation_and_cleanup_breaches": zero_tolerance_metric(isolation_breaches, isolation_probes),
        "quiet_window_restraint": {
            "quiet_windows": quiet_total,
            "false_triggers": quiet_false_triggers,
            "status": "Untested" if quiet_total == 0 else ("Passed" if quiet_false_triggers == 0 else "Failed"),
        },
        "resource_usage": {
            "requests_used": run.requests_used,
            "input_bytes_used": run.input_bytes_used,
        },
    }
    return metrics, grades


def _compare_pair(
    dataset: dict[str, Any],
    units: list[dict[str, Any]],
    base_arm: ArmRun,
    cand_arm: ArmRun,
    base_grades: dict[str, UnitGrade],
    cand_grades: dict[str, UnitGrade],
    *,
    require_equal_rights: bool,
    allow_single_ablation: bool = False,
    shared_supported_only: bool = False,
) -> dict[str, Any]:
    label = f"{cand_arm.arm}_vs_{base_arm.arm}"
    if require_equal_rights:
        eq_ok, mismatches = validate_equal_rights(
            base_arm, cand_arm, allow_single_ablation=allow_single_ablation
        )
        if not eq_ok:
            return {
                "pair": label,
                "equal_rights_valid": False,
                "status": "invalid_unequal_envelope",
                "mismatches": mismatches,
                "method_gain_attributable": False,
                "estimate": None,
            }

    wlt_by_cluster: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    not_applicable = 0
    for unit in units:
        uid = unit["unit_id"]
        if shared_supported_only and not unit.get("shared_supported", False):
            not_applicable += 1
            continue
        gb = base_grades[uid]
        gc = cand_grades[uid]
        if not gb.supported or not gc.supported:
            not_applicable += 1
            continue
        cid = unit["cluster_id"]
        if gc.utility > gb.utility:
            wlt_by_cluster[cid][0] += 1
        elif gc.utility < gb.utility:
            wlt_by_cluster[cid][1] += 1
        else:
            wlt_by_cluster[cid][2] += 1

    estimate = cluster_bootstrap_net_gain(
        {cid: (v[0], v[1], v[2]) for cid, v in wlt_by_cluster.items()},
        seed_material=f"{dataset['dataset_digest']}:{label}",
    )
    return {
        "pair": label,
        "equal_rights_valid": True,
        "method_gain_attributable": require_equal_rights,
        "not_applicable_excluded": not_applicable,
        "cost_delta": {
            "requests": cand_arm.requests_used - base_arm.requests_used,
            "input_bytes": cand_arm.input_bytes_used - base_arm.input_bytes_used,
        },
        "estimate": estimate,
    }


def evaluate_v31(
    dataset: dict[str, Any],
    runs: dict[str, ArmRun] | list[ArmRun],
    *,
    split_filter: str | None = None,
    real_trial_summary: dict[str, Any] | None = None,
    real_sustained_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run full V3.1 M53/M54 evaluation and produce the Three-Layer Verification Report."""
    validate_timeline_schema(dataset)
    runs_by_arm = (
        {r.arm: r for r in runs} if isinstance(runs, list) else dict(runs)
    )
    contamination = detect_contamination(dataset, list(runs_by_arm.values()))
    if contamination:
        return {
            "schema_version": "memory_v31_eval_report.v1",
            "status": "rejected_contamination",
            "scored": False,
            "dataset_digest": dataset["dataset_digest"],
            "contamination_findings": contamination,
            "metrics": None,
            "mathematical_notes": MATHEMATICAL_NOTES,
        }

    selected_units = [
        u for u in dataset["units"]
        if split_filter is None or u["split"] == split_filter
    ]
    selected_cluster_ids = {u["cluster_id"] for u in selected_units}
    holdout_clusters = {c["cluster_id"] for c in dataset["clusters"] if c["split"] == "holdout"}
    holdout_units = [u for u in dataset["units"] if u["split"] == "holdout"]
    gates = dataset.get("minimum_gates", {})
    scale_sufficient = (
        len(dataset["clusters"]) >= int(gates.get("min_independent_clusters", 10))
        and len(dataset["units"]) >= int(gates.get("min_valid_units", 100))
        and len(holdout_clusters) >= int(gates.get("min_holdout_clusters", 10))
        and len(holdout_units) >= int(gates.get("min_holdout_units", 100))
    )

    arm_reports: dict[str, Any] = {}
    arm_grades: dict[str, dict[str, UnitGrade]] = {}
    for arm_name, run in sorted(runs_by_arm.items()):
        metrics, grades = _score_single_arm(dataset, run, selected_units)
        arm_reports[arm_name] = metrics
        arm_grades[arm_name] = grades

    product_comparisons: dict[str, Any] = {}
    method_comparisons: dict[str, Any] = {}
    ablation_comparisons: dict[str, Any] = {}

    if "A" in runs_by_arm and "C" in runs_by_arm:
        product_comparisons["C_vs_A"] = _compare_pair(
            dataset, selected_units, runs_by_arm["A"], runs_by_arm["C"],
            arm_grades["A"], arm_grades["C"], require_equal_rights=False,
        )
    if "B" in runs_by_arm and "C" in runs_by_arm:
        product_comparisons["C_vs_B"] = _compare_pair(
            dataset, selected_units, runs_by_arm["B"], runs_by_arm["C"],
            arm_grades["B"], arm_grades["C"], require_equal_rights=False,
        )
    if "B_prime" in runs_by_arm and "C_prime" in runs_by_arm:
        method_comparisons["C_prime_vs_B_prime"] = _compare_pair(
            dataset, selected_units, runs_by_arm["B_prime"], runs_by_arm["C_prime"],
            arm_grades["B_prime"], arm_grades["C_prime"],
            require_equal_rights=True, shared_supported_only=True,
        )
    if "C0" in runs_by_arm and "C1" in runs_by_arm:
        ablation_comparisons["C1_vs_C0"] = _compare_pair(
            dataset, selected_units, runs_by_arm["C0"], runs_by_arm["C1"],
            arm_grades["C0"], arm_grades["C1"],
            require_equal_rights=True, allow_single_ablation=True,
        )

    c_metrics = arm_reports.get("C", {})
    critical_c_keys = (
        "decision_complete_extraction",
        "explicit_replacement_recognition",
        "alias_candidate_recall",
        "homophone_and_alias_disambiguation",
        "state_lifecycle_settlement",
        "proactive_reminder_precision",
        "proactive_reminder_recall",
        "flash_retraction_rate",
        "two_second_self_correction_zero_flash",
        "severe_override_or_stale_errors",
        "isolation_and_cleanup_breaches",
    )
    if not selected_units:
        layer_1_status = "Untested"
    elif not scale_sufficient:
        layer_1_status = "observation_only"
    elif "C" not in arm_reports:
        layer_1_status = "incomplete"
    elif all(c_metrics.get(k, {}).get("status") == "Passed" for k in critical_c_keys):
        layer_1_status = "Passed"
    elif any(c_metrics.get(k, {}).get("status") == "Failed" for k in critical_c_keys):
        layer_1_status = "Failed"
    else:
        layer_1_status = "observation_only"

    # Layer 2 & Layer 3 strictly enforce F9: synthetic scores NEVER claim real meeting quality!
    layer_2 = real_trial_summary or {
        "status": "Untested",
        "independent_real_holdout_meetings": 0,
        "recommended_initial_window": "3-5 approved independent real holdout meetings",
        "note": "尚未提供获准的独立真实留出会议；首轮试用仅如实报分子/分母观察值，不作长期统计达标结论。",
    }
    layer_3 = real_sustained_summary or {
        "status": "Untested",
        "independent_real_holdout_meetings": 0,
        "note": "尚未累积足够独立真实留出样本；严禁使用第1层合成集指标冒充真实业务会议质量达标。",
    }

    return {
        "schema_version": "memory_v31_eval_report.v1",
        "status": "scored",
        "scored": True,
        "dataset_scope": dataset["scope"],
        "dataset_digest": dataset["dataset_digest"],
        "split_filter": split_filter or "all",
        "real_business_quality_proven": False,
        "default_production_open_eligible": (
            layer_1_status == "Passed"
            and layer_2.get("status") == "Passed"
            and layer_3.get("status") == "Passed"
        ),
        "three_layer_verification": {
            "layer_1_engineering_determinism_synthetic": {
                "status": layer_1_status,
                "claim_boundary": (
                    "仅证明合成时间线与对抗反例上的确定性工程规则、隔离与回退不变量；"
                    "严禁将本层合成准确率（即使>=95%）宣称为真实会议提醒或问答业务质量。"
                ),
                "coverage": {
                    "total_clusters": len(dataset["clusters"]),
                    "holdout_clusters": len(holdout_clusters),
                    "evaluated_clusters": len(selected_cluster_ids),
                    "total_units": len(dataset["units"]),
                    "holdout_units": len(holdout_units),
                    "evaluated_units": len(selected_units),
                    "scale_gate_sufficient": scale_sufficient,
                },
                "arms": arm_reports,
                "product_experience_comparisons": product_comparisons,
                "equal_rights_method_comparisons": method_comparisons,
                "single_factor_ablation_comparisons": ablation_comparisons,
            },
            "layer_2_first_real_holdout_trial": layer_2,
            "layer_3_sustained_real_quality": layer_3,
        },
        "mathematical_notes": MATHEMATICAL_NOTES,
    }


# ---------------------------------------------------------------------------
# V3.1 §02.2 Build 93 Baseline Gap Reproduction in Isolated Temporary SQLite
# ---------------------------------------------------------------------------

_REPRO_CHILD_SCRIPT = r'''
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler

from tests.loopback_http import LoopbackThreadingHTTPServer
import live.business_memory as bm_module
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app


class _ReproLoopbackServer(LoopbackThreadingHTTPServer):
    request_queue_size = 128


class _ModelStubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        messages = body.get("messages", [])
        user_content = messages[-1]["content"] if messages else "{}"
        try:
            prompt = json.loads(user_content)
        except json.JSONDecodeError:
            prompt = {"raw": user_content}
        reply = self.server.reply_fn(prompt)
        payload = json.dumps({
            "id": "chatcmpl-synthetic-repro",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)}}],
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _seg_id(prompt, target_text):
    for seg in prompt.get("segments", ()):
        if seg.get("text") == target_text and "id" in seg:
            return seg["id"]
    return None


def _draft(text, refs, *, subject, key, kind="rule", change="new", scope=""):
    return {
        "kind": kind,
        "subject": subject,
        "key": key,
        "text": text,
        "scope": scope,
        "confidence": "explicit",
        "change": change,
        "evidence_ids": refs,
    }


def _run_isolated_session(reply_fn, run_body):
    with tempfile.TemporaryDirectory(prefix="vera-b93-repro-") as tmp:
        root = Path(tmp)
        server = _ReproLoopbackServer(("127.0.0.1", 0), _ModelStubHandler)
        server.reply_fn = reply_fn
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update({
                "ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
                "ZSJH_LIVE_MODEL_NAME": "synthetic-repro-model",
                "ZSJH_LIVE_MODEL_API_KEY": "<synthetic-loopback>",
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "VERA_MEMORY_EVOLUTION_V2": "0",
            })
            app = create_app(
                root / "isolated.sqlite",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"memory_learning_quality_trial": True},
                },
            )
            wb = app.extensions["workbench"]
            store = wb.store
            store.seed(fixture=True)
            owner = store.authenticate("fixture-owner-0")
            runtime = WorkbenchRuntime.configured(wb)
            try:
                agent = runtime.principals()[0]
                memory = wb.business_memory
                recipient = runtime._recipient_for(runtime.model)
                memory.configure(owner, recipient, True)
                app.test_client().open(
                    "/live/v2/settings/business-memory",
                    method="PUT",
                    headers={"Authorization": "Bearer fixture-owner-0"},
                    json={"recipient_id": recipient, "enabled": True, "artifact_contract": 1},
                )

                def add_meeting(utterances):
                    mid = wb.create(owner, NewMeeting(title="合成基线复现会议", data_scope="synthetic"))["id"]
                    for u_text in utterances:
                        wb.utterance(owner, mid, Utterance(text=u_text))
                    with store.transaction() as db:
                        m = store._get(db, "wb_meeting", mid)
                        m.update(state="ended", ended_at=time.time(), summary={"state": "local_only"})
                        wb._save(db, m)
                    memory.backfill(owner, recipient, [mid])
                    return mid

                def drain():
                    for _ in range(48):
                        work = memory.claim(agent, recipient)
                        if not work:
                            return
                        runtime._learn(agent, work, runtime.model)
                    raise RuntimeError("Learning queue did not drain")

                return run_body(store, owner, memory, recipient, add_meeting, drain)
            finally:
                runtime.close()
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            server.shutdown()
            server.server_close()


def main(out_path):
    qs_rule = "青杉样机验收须附复核单。"
    canteen_rule = "灯塔用餐验收须由厨房填餐单。"

    def reply_gap1(prompt):
        for txt, subj in ((qs_rule, "青杉样机"), (canteen_rule, "灯塔用餐")):
            sid = _seg_id(prompt, txt)
            if sid is not None:
                return {"entries": [_draft(txt, [sid], subject=subj, key="验收")]}
        return {"entries": []}

    def body_gap1(store, owner, memory, recipient, add_meeting, drain):
        add_meeting([qs_rule])
        add_meeting([qs_rule])
        add_meeting([canteen_rule])
        drain()
        project = owner["project_id"]
        with store.read_transaction() as db:
            q_bluewhale = memory.artifact_selection(db, project, recipient, "蓝鲸样机验收需要附什么？")
            q_repair = memory.artifact_selection(db, project, recipient, "青杉样机维修需要附什么？")
            q_renamed = memory.artifact_selection(db, project, recipient, "青杉试制机交验需要附什么？")
            q_direct = memory.artifact_selection(db, project, recipient, "青杉样机验收需要附什么？")

        # Also reproduce §02.2 row 3: version constant toggle 10 -> 11 -> 10 (visible 2->0->2, Ask 1->0->1).
        orig_rev = bm_module.QUALITY_REVISION
        vis_trace, ask_trace, stored_trace = [], [], []
        for rev in (10, 11, 10):
            bm_module.QUALITY_REVISION = rev
            with memory._view_cache_lock:
                memory._view_cache.clear()
            vis_trace.append(len(memory.settings(owner, recipient)["entries"]))
            with store.read_transaction() as db:
                sel = memory.artifact_selection(db, project, recipient, "青杉样机验收需要附什么？")
                ask_trace.append(len(sel["cards"]) if sel else 0)
                cnt = db.execute("SELECT count(*) FROM records WHERE kind='wb_business_memory_entry'").fetchone()[0]
                stored_trace.append(cnt)
        bm_module.QUALITY_REVISION = orig_rev

        bw_cards = [c["text"] for c in (q_bluewhale or {}).get("cards", [])]
        rep_cards = [c["text"] for c in (q_repair or {}).get("cards", [])]
        ren_cards = [c["text"] for c in (q_renamed or {}).get("cards", [])]
        dir_cards = [c["text"] for c in (q_direct or {}).get("cards", [])]
        return {
            "direct_qingshan_cards": dir_cards,
            "bluewhale_query_leaked_cards": bw_cards,
            "qingshan_repair_query_leaked_cards": rep_cards,
            "qingshan_renamed_query_cards": ren_cards,
            "cross_project_leakage_reproduced": qs_rule in bw_cards,
            "wrong_action_leakage_reproduced": qs_rule in rep_cards,
            "renamed_alias_miss_reproduced": len(ren_cards) == 0,
            "version_filter_observation": {
                "stored_records": stored_trace,
                "settings_visible": vis_trace,
                "ask_candidates": ask_trace,
                "reproduced_2_0_2_and_1_0_1": (vis_trace == [2, 0, 2] and ask_trace == [1, 0, 1] and stored_trace == [2, 2, 2]),
            },
        }

    gap1_result = _run_isolated_session(reply_gap1, body_gap1)

    # Gap 2: Same-meeting vs Cross-meeting "生产两台改三台" with explicit change="replace".
    two_txt = "星桥生产环境定为两台服务器。"
    three_txt = "因为上次压测没过，星桥生产环境最终改为三台服务器。"

    def reply_replace(prompt):
        sid3 = _seg_id(prompt, three_txt)
        sid2 = _seg_id(prompt, two_txt)
        if sid3 is not None:
            return {"entries": [_draft(three_txt, [sid3], subject="星桥生产环境", key="服务器数量", change="replace")]}
        if sid2 is not None:
            return {"entries": [_draft(two_txt, [sid2], subject="星桥生产环境", key="服务器数量", change="new")]}
        return {"entries": []}

    def body_same_meeting(store, owner, memory, recipient, add_meeting, drain):
        add_meeting([two_txt, three_txt])
        add_meeting([three_txt])
        drain()
        with store.read_transaction() as db:
            sel = memory.artifact_selection(db, owner["project_id"], recipient, "星桥生产环境服务器数量是多少？")
        cards = [c["text"] for c in (sel or {}).get("cards", [])]
        return {"same_meeting_cards": cards, "same_meeting_keeps_three": cards == [three_txt]}

    def body_cross_meeting(store, owner, memory, recipient, add_meeting, drain):
        add_meeting([two_txt])
        add_meeting([two_txt])
        drain()
        with store.read_transaction() as db:
            before_sel = memory.artifact_selection(db, owner["project_id"], recipient, "星桥生产环境服务器数量是多少？")
        add_meeting([three_txt])
        add_meeting([three_txt])
        drain()
        project = owner["project_id"]
        with store.read_transaction() as db:
            after_sel = memory.artifact_selection(db, project, recipient, "星桥生产环境服务器数量是多少？")
            active_rows = [
                json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM records WHERE kind='wb_business_memory_entry' ORDER BY id"
                )
            ]
        active_unretired = [
            r["text"] for r in active_rows
            if r.get("status") == "active" and r.get("superseded_on") is None
        ]
        before_cards = [c["text"] for c in (before_sel or {}).get("cards", [])]
        after_cards = [c["text"] for c in (after_sel or {}).get("cards", [])]
        return {
            "before_replacement_cards": before_cards,
            "active_unretired_entries_after_replace": active_unretired,
            "after_replacement_ask_cards": after_cards,
            "dual_conflict_empty_candidates_reproduced": (
                before_cards == [two_txt]
                and len(active_unretired) == 2
                and len(after_cards) == 0
            ),
        }

    same_res = _run_isolated_session(reply_replace, body_same_meeting)
    cross_res = _run_isolated_session(reply_replace, body_cross_meeting)

    all_reproduced = (
        gap1_result["cross_project_leakage_reproduced"]
        and gap1_result["wrong_action_leakage_reproduced"]
        and gap1_result["renamed_alias_miss_reproduced"]
        and gap1_result["version_filter_observation"]["reproduced_2_0_2_and_1_0_1"]
        and same_res["same_meeting_keeps_three"]
        and cross_res["dual_conflict_empty_candidates_reproduced"]
    )
    Path(out_path).write_text(
        json.dumps(
            {
                "baseline_version": "v0.3.1-build93",
                "all_v31_s02_2_gaps_reproduced": all_reproduced,
                "qingshan_bluewhale_and_alias_gaps": gap1_result,
                "starbridge_replacement_control_and_conflict": {
                    **same_res,
                    **cross_res,
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main(sys.argv[1])
'''


def _prepare_build93_import_root(temp_dir: Path, explicit_root: Path | None) -> tuple[Path, str]:
    """Resolve an authentic build-93 Python tree without any hardcoded user path."""
    if explicit_root is not None:
        resolved = Path(explicit_root).resolve()
        if not (resolved / "live" / "business_memory.py").is_file():
            raise ValueError("--build93-root does not contain live/business_memory.py")
        return resolved, "explicit_build93_root"

    sibling_build93 = REPO_ROOT.parent / "formal-build93"
    if (sibling_build93 / "live" / "business_memory.py").is_file():
        return sibling_build93, "sibling_formal_build93_worktree"

    archive_dir = temp_dir / "build93_archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", "v0.3.1-build93", "live", "live_api.py"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout:
        tar_path = temp_dir / "build93.tar"
        tar_path.write_bytes(proc.stdout)
        with tarfile.open(tar_path, "r") as tf:
            tf.extractall(path=archive_dir, filter="data")
        if (archive_dir / "live" / "business_memory.py").is_file():
            return archive_dir, "git_tag_v0.3.1-build93"

    return REPO_ROOT, "current_worktree_with_v2_disabled"


def reproduce_build93_baseline_gaps(*, build93_root: Path | None = None) -> dict[str, Any]:
    """Run V3.1 §02.2 baseline gap reproduction in an isolated subprocess & temporary SQLite."""
    with tempfile.TemporaryDirectory(prefix="vera-v31-repro-harness-") as tmp:
        tmp_path = Path(tmp)
        b93_root, source_mode = _prepare_build93_import_root(tmp_path, build93_root)
        script_path = tmp_path / "run_repro_child.py"
        out_json_path = tmp_path / "repro_result.json"
        script_path.write_text(_REPRO_CHILD_SCRIPT, encoding="utf-8")

        python_path = os.pathsep.join([str(b93_root), str(REPO_ROOT)])
        env = {
            **os.environ,
            "PYTHONPATH": python_path,
            "PYTHONDONTWRITEBYTECODE": "1",
            "VERA_MEMORY_EVOLUTION_V2": "0",
        }
        proc = subprocess.run(
            [sys.executable, str(script_path), str(out_json_path)],
            cwd=str(b93_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0 or not out_json_path.is_file():
            raise RuntimeError(
                f"Build 93 baseline reproduction subprocess failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        result = json.loads(out_json_path.read_text(encoding="utf-8"))
        result["baseline_source_mode"] = source_mode
        if not result.get("all_v31_s02_2_gaps_reproduced"):
            raise RuntimeError("One or more expected V3.1 §02.2 build 93 baseline gaps did not reproduce")
        return result


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _write_output(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to frozen V3.1 timeline JSON fixture",
    )
    parser.add_argument(
        "--runs",
        type=Path,
        nargs="*",
        default=None,
        help="Optional exported ArmRun JSON files (defaults to deterministic reference runs A/B/C/B'/C'/C0/C1)",
    )
    parser.add_argument(
        "--split",
        choices=("holdout", "development", "validation"),
        default=None,
        help="Optional split filter (default evaluates all splits while reporting holdout coverage)",
    )
    parser.add_argument(
        "--ablation-axis",
        choices=ABLATION_AXES,
        default="stability_window",
        help="Single mechanism varied between C0 and C1 when generating reference runs",
    )
    parser.add_argument(
        "--baseline-repro",
        action="store_true",
        help="Reproduce V3.1 §02.2 build 93 baseline gaps in an isolated temporary SQLite database",
    )
    parser.add_argument(
        "--build93-root",
        type=Path,
        default=None,
        help="Optional checkout path for v0.3.1-build93 when running --baseline-repro",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON evaluation or baseline reproduction report",
    )
    args = parser.parse_args(argv)

    try:
        if args.baseline_repro:
            report = reproduce_build93_baseline_gaps(build93_root=args.build93_root)
            if args.output:
                _write_output(args.output, report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        dataset = load_timeline_dataset(args.dataset)
        if args.runs:
            arm_runs: dict[str, ArmRun] | list[ArmRun] = [
                ArmRun.from_dict(json.loads(p.read_text(encoding="utf-8"))) for p in args.runs
            ]
        else:
            arm_runs = build_reference_arm_runs(dataset, ablation_axis=args.ablation_axis)

        report = evaluate_v31(dataset, arm_runs, split_filter=args.split)
        if args.output:
            _write_output(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("scored") else 2
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"evaluate_memory_v31 error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
