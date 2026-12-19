"""External monotonic-clock first-paint measurement and stage correlation.

Measures operation-to-first-visible latency from an external driver using a
single monotonic clock (no production probes, no cross-process wall-clock
subtraction, and zero private titles, utterances, queries, URLs, or paths).
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable


# Lease and document events describe local work, not HTTP dispatch or receipt.
# Only an external driver observing the transport may report handoff/returned.
DATABASE_STAGES = {
    "research.started": "claimed",
    "research.synthesizing": "synthesizing",
    "research.completed": "completed",
    "research.failed": "failed",
    "document.saved": "saved",
    "document.save_failed": "save_failed",
}
ALLOWED_BACKEND_STAGES = ("handoff", "returned", *DATABASE_STAGES.values())
FORBIDDEN_REPORT_KEYS = frozenset({
    "title", "text", "quote", "public_query", "query", "url", "base_url",
    "api_key", "token", "authorization", "path", "directory", "output_root",
    "content", "markdown", "body",
})


def nearest_rank_percentile(values: Iterable[float], percentile: int) -> float | None:
    """Return the 1-based ceil(p/100 * n) ascending item (T02.7 / T08.5 rule)."""
    if not (0 < percentile <= 100):
        raise ValueError("percentile must be in (0, 100]")
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return None
    index = max(1, math.ceil(len(ordered) * percentile / 100)) - 1
    return round(ordered[index], 3)


def latency_summary(values_ms: Iterable[float]) -> dict[str, int | float | None]:
    ordered = sorted(float(v) for v in values_ms)
    return {
        "n": len(ordered),
        "min_ms": round(ordered[0], 3) if ordered else None,
        "p50_ms": nearest_rank_percentile(ordered, 50),
        "p95_ms": nearest_rank_percentile(ordered, 95),
        "max_ms": round(ordered[-1], 3) if ordered else None,
    }


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value >= 1 else None


def _attempt_key(meeting_id: str, question_id: str, version: int, generation: int) -> tuple[str, str, int, int]:
    if not isinstance(meeting_id, str) or not meeting_id:
        raise ValueError("meeting_id is required")
    if not isinstance(question_id, str) or not question_id:
        raise ValueError("question_id is required")
    if _positive_int(version) is None:
        raise ValueError("version must be a positive integer")
    if _positive_int(generation) is None:
        raise ValueError("generation must be a positive integer")
    return (meeting_id, question_id, version, generation)


def _attempt_id_dict(key: tuple[str, str, int, int]) -> dict[str, str | int]:
    mid, qid, ver, gen = key
    return {"meeting_id": mid, "question_id": qid, "version": ver, "generation": gen}


class FirstPaintRecorder:
    """Single-monotonic-clock external driver recorder for W01 (T01.2) and W02 (T02.7)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._seq = 0
        self._attempts: dict[tuple[str, str, int, int], dict] = {}
        self._unmatched_backend_stages: list[dict] = []

    def has_attempt(self, meeting_id: str, question_id: str, version: int = 1, generation: int = 1) -> bool:
        return _attempt_key(meeting_id, question_id, version, generation) in self._attempts

    def record_unmatched_backend_stage(self, item: dict) -> None:
        stage = item.get("stage")
        if stage not in ALLOWED_BACKEND_STAGES:
            raise ValueError(f"stage must be one of {ALLOWED_BACKEND_STAGES}, got {stage!r}")
        self._unmatched_backend_stages.append({
            "meeting_id": item["meeting_id"],
            "question_id": item["question_id"],
            "version": _positive_int(item.get("version")),
            "generation": _positive_int(item.get("generation")),
            "stage": stage,
            "seq": int(item["seq"]),
        })

    def now_ms(self) -> float:
        return float(self._clock()) * 1000.0

    def _ensure_attempt(
        self,
        meeting_id: str,
        question_id: str,
        version: int = 1,
        generation: int = 1,
        *,
        manual: bool = False,
        expected_in_viewport: bool = False,
    ) -> dict:
        key = _attempt_key(meeting_id, question_id, version, generation)
        entry = self._attempts.get(key)
        if entry is None:
            entry = {
                "key": key,
                "manual": bool(manual),
                "expected_in_viewport": bool(expected_in_viewport),
                "action_ms": None,
                "rendered_ever": False,
                "pending_visible_ms": None,
                "pending_frame_seq": None,
                "first_visible_ms": None,
                "visible_recorded_count": 0,
                "last_reason_unseen": "unrendered",
                "backend_stages": [],
                "database_stages": [],
            }
            self._attempts[key] = entry
        else:
            if manual:
                entry["manual"] = True
            if expected_in_viewport:
                entry["expected_in_viewport"] = True
        return entry

    def record_action(
        self,
        meeting_id: str,
        question_id: str,
        version: int = 1,
        generation: int = 1,
        *,
        at_ms: float | None = None,
        manual: bool = False,
        expected_in_viewport: bool = False,
    ) -> float:
        """Record the operation trigger timestamp on the driver's monotonic clock."""
        ts = self.now_ms() if at_ms is None else float(at_ms)
        entry = self._ensure_attempt(
            meeting_id, question_id, version, generation,
            manual=manual, expected_in_viewport=expected_in_viewport,
        )
        if entry["action_ms"] is None:
            entry["action_ms"] = ts
        return entry["action_ms"]

    def record_backend_stage(
        self,
        meeting_id: str,
        question_id: str,
        stage: str,
        *,
        version: int | None = None,
        generation: int | None = None,
        event_seq: int | None = None,
        from_database: bool = False,
    ) -> None:
        """Keep driver and SQLite sequences independent; they have no common origin."""
        if stage not in ALLOWED_BACKEND_STAGES:
            raise ValueError(f"stage must be one of {ALLOWED_BACKEND_STAGES}, got {stage!r}")
        self._seq += 1
        seq_val = int(event_seq) if event_seq is not None else self._seq
        if _positive_int(version) is None or _positive_int(generation) is None:
            self.record_unmatched_backend_stage(dict(
                meeting_id=meeting_id, question_id=question_id, version=version,
                generation=generation, stage=stage, seq=seq_val,
            ))
            return
        entry = self._ensure_attempt(meeting_id, question_id, version, generation)
        stages = entry["database_stages" if from_database else "backend_stages"]
        if stages and seq_val < stages[-1]["seq"]:
            raise ValueError("backend stages must follow non-decreasing event sequence order")
        stages.append({"stage": stage, "seq": seq_val})

    def observe_card(
        self,
        meeting_id: str,
        question_id: str,
        version: int = 1,
        generation: int = 1,
        *,
        rendered: bool,
        window_focused: bool,
        in_viewport: bool,
        readable: bool = True,
        collapsed: bool = False,
        next_frame_readable: bool | None = None,
        at_ms: float | None = None,
        manual: bool = False,
        expected_in_viewport: bool = False,
    ) -> bool:
        """Observe one UI poll/frame for (meeting_id, question_id, version, generation).

        First paint requires:
        1. rendered in DOM,
        2. window has focus (background windows do not qualify),
        3. card is in viewport and not inside a collapsed group,
        4. card is readable on this frame AND still readable on the next frame
           (either verified via `next_frame_readable=True`, or confirmed across
           two consecutive `observe_card` calls with `next_frame_readable=None`).

        Deduplicated strictly by (meeting_id, question_id, version, generation):
        re-collapsing and re-expanding never records a second first paint.
        """
        ts = self.now_ms() if at_ms is None else float(at_ms)
        if entry_action := self._attempts.get(_attempt_key(meeting_id, question_id, version, generation)):
            if entry_action["action_ms"] is not None and ts < entry_action["action_ms"]:
                raise ValueError("monotonic observation timestamp cannot precede action_ms")
        entry = self._ensure_attempt(
            meeting_id, question_id, version, generation,
            manual=manual, expected_in_viewport=expected_in_viewport,
        )
        if entry["action_ms"] is not None and ts < entry["action_ms"]:
            raise ValueError("monotonic observation timestamp cannot precede action_ms")

        self._seq += 1
        if entry["first_visible_ms"] is not None:
            # Already recorded once for this exact (meeting, question, version, generation).
            return False

        if not rendered:
            entry["pending_visible_ms"] = None
            entry["pending_frame_seq"] = None
            if not entry["rendered_ever"]:
                entry["last_reason_unseen"] = "unrendered"
            return False

        entry["rendered_ever"] = True
        frame_qualifies = bool(window_focused and in_viewport and not collapsed and readable)
        if not frame_qualifies:
            entry["pending_visible_ms"] = None
            entry["pending_frame_seq"] = None
            if not window_focused:
                entry["last_reason_unseen"] = "background_unfocused"
            elif collapsed:
                entry["last_reason_unseen"] = "collapsed"
            elif not in_viewport:
                entry["last_reason_unseen"] = "outside_viewport"
            else:
                entry["last_reason_unseen"] = "unreadable"
            return False

        if next_frame_readable is True:
            entry["first_visible_ms"] = ts
            entry["visible_recorded_count"] = 1
            entry["pending_visible_ms"] = None
            entry["pending_frame_seq"] = None
            entry["last_reason_unseen"] = None
            return True

        if next_frame_readable is False:
            entry["pending_visible_ms"] = None
            entry["pending_frame_seq"] = None
            entry["last_reason_unseen"] = "transient_single_frame"
            return False

        # Two-frame confirmation mode (`next_frame_readable is None`):
        if entry["pending_visible_ms"] is not None:
            entry["first_visible_ms"] = entry["pending_visible_ms"]
            entry["visible_recorded_count"] = 1
            entry["pending_visible_ms"] = None
            entry["pending_frame_seq"] = None
            entry["last_reason_unseen"] = None
            return True

        entry["pending_visible_ms"] = ts
        entry["pending_frame_seq"] = self._seq
        entry["last_reason_unseen"] = "awaiting_next_frame"
        return False

    def ingest_trace(self, events: Iterable[dict]) -> None:
        """Replay sanitized external driver trace records."""
        for raw in events:
            kind = raw.get("event")
            mid = raw["meeting_id"]
            qid = raw["question_id"]
            ver = raw.get("version")
            gen = raw.get("generation")
            if kind == "action":
                self.record_action(
                    mid, qid, ver, gen,
                    at_ms=raw["at_ms"],
                    manual=bool(raw.get("manual", False)),
                    expected_in_viewport=bool(raw.get("expected_in_viewport", False)),
                )
            elif kind == "backend_stage":
                self.record_backend_stage(
                    mid, qid, raw["stage"],
                    version=ver, generation=gen,
                    event_seq=raw.get("seq"),
                )
            elif kind == "frame":
                self.observe_card(
                    mid, qid, ver, gen,
                    rendered=bool(raw.get("rendered", False)),
                    window_focused=bool(raw.get("window_focused", False)),
                    in_viewport=bool(raw.get("in_viewport", False)),
                    readable=bool(raw.get("readable", True)),
                    collapsed=bool(raw.get("collapsed", False)),
                    next_frame_readable=raw.get("next_frame_readable"),
                    at_ms=raw["at_ms"],
                    manual=bool(raw.get("manual", False)),
                    expected_in_viewport=bool(raw.get("expected_in_viewport", False)),
                )
            else:
                raise ValueError(f"unknown trace event kind: {kind!r}")

    def report(self) -> dict:
        unrendered = []
        rendered_unseen = []
        visible = []
        visible_latencies = []
        manual_visible_latencies = []
        manual_viewport_unseen = []
        stage_totals = dict.fromkeys((*ALLOWED_BACKEND_STAGES, "first_paint"), 0)

        for key in sorted(self._attempts):
            entry = self._attempts[key]
            base = _attempt_id_dict(key)
            ordered_stages = [s["stage"] for s in entry["backend_stages"]]
            database_stages = [s["stage"] for s in entry["database_stages"]]
            for st in set(ordered_stages).union(database_stages):
                stage_totals[st] += 1
            record = {
                **base,
                "manual": entry["manual"],
                "backend_stages": ordered_stages,
                "database_stages": database_stages,
            }
            if entry["first_visible_ms"] is not None:
                stage_totals["first_paint"] += 1
                elapsed = (
                    round(entry["first_visible_ms"] - entry["action_ms"], 3)
                    if entry["action_ms"] is not None else None
                )
                if elapsed is not None:
                    visible_latencies.append(elapsed)
                    if entry["manual"]:
                        manual_visible_latencies.append(elapsed)
                visible.append({**record, "action_to_visible_ms": elapsed})
            elif entry["rendered_ever"]:
                rendered_unseen.append({**record, "reason": entry["last_reason_unseen"] or "unseen"})
                if entry["manual"] and entry["expected_in_viewport"]:
                    manual_viewport_unseen.append(base)
            else:
                unrendered.append({**record, "reason": "unrendered"})
                if entry["manual"] and entry["expected_in_viewport"]:
                    manual_viewport_unseen.append(base)

        return {
            "counts": {
                "total_attempts": len(self._attempts),
                "unrendered": len(unrendered),
                "rendered_unseen": len(rendered_unseen),
                "visible": len(visible),
                **stage_totals,
            },
            "unrendered": unrendered,
            "rendered_unseen": rendered_unseen,
            "visible": visible,
            "action_to_visible": latency_summary(visible_latencies),
            "manual_action_to_visible": latency_summary(manual_visible_latencies),
            "manual_in_viewport_unseen": manual_viewport_unseen,
            "unmatched_backend_stages": list(self._unmatched_backend_stages),
        }


def correlate_database_stages(
    db: sqlite3.Connection,
    meeting_id: str,
    recorder: FirstPaintRecorder | None = None,
    *,
    only_tracked: bool = False,
) -> list[dict]:
    """Use only a local event's own identity; a question's current generation may be newer."""
    placeholders = ",".join("?" for _ in DATABASE_STAGES)
    rows = db.execute(
        f"""SELECT seq, data->>'$.type', data->>'$.payload.question_id',
                   CASE WHEN json_type(data, '$.payload.version')='integer' THEN data->>'$.payload.version' END,
                   CASE WHEN json_type(data, '$.payload.generation')='integer' THEN data->>'$.payload.generation' END
            FROM events WHERE meeting=? AND data->>'$.type' IN ({placeholders})
            ORDER BY seq""",
        (meeting_id, *DATABASE_STAGES),
    )
    correlated = []
    for seq, ev_type, qid, ev_ver, ev_gen in rows:
        if not isinstance(qid, str) or not qid:
            continue
        ver = _positive_int(ev_ver)
        gen = _positive_int(ev_gen)
        stage = DATABASE_STAGES[ev_type]
        item = {
            "meeting_id": meeting_id,
            "question_id": qid,
            "version": ver,
            "generation": gen,
            "stage": stage,
            "seq": int(seq),
        }
        if ver is None or gen is None:
            if recorder is not None:
                recorder.record_unmatched_backend_stage(item)
            continue
        correlated.append(item)
        if recorder is not None:
            if only_tracked and not recorder.has_attempt(meeting_id, qid, ver, gen):
                recorder.record_unmatched_backend_stage(item)
            else:
                recorder.record_backend_stage(
                    meeting_id, qid, stage,
                    version=ver, generation=gen, event_seq=int(seq), from_database=True,
                )
    return correlated


def evaluate_t02_7_regression(
    baseline_ms: Iterable[float],
    candidate_ms: Iterable[float],
    *,
    candidate_in_viewport_unseen: int = 0,
    min_pairs: int = 20,
    max_delta_ms: float = 150.0,
    max_delta_ratio: float = 0.20,
) -> dict:
    """Evaluate T02.7 manual first-paint P95 regression gate."""
    base_list = [float(x) for x in baseline_ms]
    cand_list = [float(x) for x in candidate_ms]
    base_p95 = nearest_rank_percentile(base_list, 95)
    cand_p95 = nearest_rank_percentile(cand_list, 95)
    enough_pairs = len(base_list) >= min_pairs and len(cand_list) >= min_pairs
    delta_ms = round(cand_p95 - base_p95, 3) if (base_p95 is not None and cand_p95 is not None) else None
    if base_p95 is None or cand_p95 is None:
        p95_regressed = False
        delta_ratio = None
    elif base_p95 == 0:
        delta_ratio = None
        p95_regressed = delta_ms > max_delta_ms
    else:
        delta_ratio = round(delta_ms / base_p95, 4)
        p95_regressed = (delta_ms > max_delta_ms) and ((delta_ms / base_p95) > max_delta_ratio)

    viewport_all_visible = candidate_in_viewport_unseen == 0
    return {
        "baseline": latency_summary(base_list),
        "candidate": latency_summary(cand_list),
        "min_pairs_required": min_pairs,
        "enough_pairs": enough_pairs,
        "candidate_in_viewport_unseen": int(candidate_in_viewport_unseen),
        "viewport_all_visible": viewport_all_visible,
        "delta_p95_ms": delta_ms,
        "delta_p95_ratio": delta_ratio,
        "p95_regressed": p95_regressed,
        "passed": bool(enough_pairs and viewport_all_visible and not p95_regressed),
    }


def _load_trace_file(path: Path) -> list[dict]:
    raw_text = path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    if raw_text.startswith("["):
        data = json.loads(raw_text)
        if not isinstance(data, list):
            raise ValueError("JSON trace must be a list of events")
        return data
    return [json.loads(line) for line in raw_text.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="JSON or JSONL external monotonic trace file")
    parser.add_argument("--database", type=Path, default=None, help="Optional read-only workspace SQLite database")
    parser.add_argument("--meeting-id", action="append", default=[], help="Meeting IDs to correlate from --database")
    parser.add_argument("--baseline-trace", type=Path, default=None, help="Optional baseline trace for T02.7 comparison")
    parser.add_argument("--min-pairs", type=int, default=20)
    args = parser.parse_args(argv)

    recorder = FirstPaintRecorder()
    recorder.ingest_trace(_load_trace_file(args.trace))
    if args.database is not None and args.meeting_id:
        uri = args.database.expanduser().resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            for mid in args.meeting_id:
                correlate_database_stages(db, mid, recorder=recorder, only_tracked=True)
    output = recorder.report()

    if args.baseline_trace is not None:
        base_rec = FirstPaintRecorder()
        base_rec.ingest_trace(_load_trace_file(args.baseline_trace))
        base_rep = base_rec.report()
        base_vals = [
            item["action_to_visible_ms"]
            for item in base_rep["visible"]
            if item["manual"] and item["action_to_visible_ms"] is not None
        ]
        cand_vals = [
            item["action_to_visible_ms"]
            for item in output["visible"]
            if item["manual"] and item["action_to_visible_ms"] is not None
        ]
        output["t02_7_comparison"] = evaluate_t02_7_regression(
            base_vals,
            cand_vals,
            candidate_in_viewport_unseen=len(output["manual_in_viewport_unseen"]),
            min_pairs=args.min_pairs,
        )

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
