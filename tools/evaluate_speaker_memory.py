#!/usr/bin/env python3
"""Score locally prepared speaker annotations, not audio or biometric templates.

The manifest must be prepared separately under the permitted recording purpose.
This tool never opens audio, credentials, model assets or application databases;
it cannot certify that two codecs really derived from the claimed recording.
Only frozen, pseudonymous time annotations and bounded scoring inputs are read.
"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re


ID = re.compile(r"[a-zA-Z0-9_.-]{1,80}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
TRACKS = {"microphone", "system"}
STEPS = {"enrollment", "development", "blind", "live"}
SCENES = {"single", "system", "dual"}
QUALITIES = {"speech", "echo", "gap", "unscored"}
MAX_MS = 24 * 60 * 60 * 1000
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_ANONYMOUS_LABELS = 128
MAX_ROWS = 150_000


@dataclass(frozen=True)
class Span:
    scope: tuple[str, str]
    start: int
    end: int
    label: str
    quality: str = "speech"


@dataclass(frozen=True)
class Exposure:
    anchor: Span
    person: str
    shown: int
    hidden: int
    level: str


def _schema(value, fields, *, optional=(), at):
    if not isinstance(value, dict) or set(fields) - value.keys() or value.keys() - (set(fields) | set(optional)):
        raise ValueError(f"invalid fields: {at}")
    return value


def _array(value, at, *, limit=MAX_ROWS):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"invalid array: {at}")
    return value


def _id(value, at):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f"invalid anonymous identifier: {at}")
    return value


def _digest(value):
    if not isinstance(value, str) or not SHA256.fullmatch(value):
        raise ValueError("require lowercase SHA256 digest")
    return value


def _choice(value, allowed, at):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"unsupported label: {at}")
    return value


def _number(value, at, *, minimum=0, maximum=MAX_MS):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid bounded integer: {at}")
    return value


def _fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "rate": numerator / denominator if denominator else None}


def _manifest(value):
    records, orders = {}, set()
    families, digests = {}, {}
    for row in _array(value["recordings"], "recordings", limit=4096):
        _schema(row, {"id", "family", "digest", "step", "order", "scene"}, at="recording")
        key = _id(row["id"], "recording.id")
        order = _number(row["order"], "recording.order", minimum=1)
        step = _choice(row["step"], STEPS, "recording.step")
        scene = _choice(row["scene"], SCENES, "recording.scene")
        family = _id(row["family"], "recording.family")
        digest = _digest(row["digest"])
        if key in records or order in orders:
            raise ValueError("recording IDs and recording order must be unique")
        # A mixed/trimmed/recoded/renamed source belongs to one recording
        # family. Equal bytes under multiple labels are forbidden even if their
        # declared families differ. Multiple codecs belong in one A32 receipt.
        if family in families or digest in digests:
            raise ValueError("recording leakage: repeated source family or digest")
        records[key] = {"order": order, "step": step, "scene": scene}
        families[family] = key
        digests[digest] = key
        orders.add(order)
    enrollment = defaultdict(list)
    for row in _array(value["enrollment"], "enrollment", limit=4096):
        _schema(row, {"person", "meeting"}, at="enrollment")
        person = _id(row["person"], "enrollment.person")
        meeting = _id(row["meeting"], "enrollment.meeting")
        source = records.get(meeting)
        if not source or source["step"] != "enrollment" or meeting in enrollment[person]:
            raise ValueError("an enrollment must refer once to a declared enrollment meeting")
        enrollment[person].append(meeting)
    return records, enrollment


def _clocks(rows):
    clocks = {}
    for row in _array(rows, "clocks", limit=4096):
        _schema(row, {"epoch", "source", "origin_ms", "duration_ms"}, at="clock")
        scope = (_id(row["epoch"], "clock.epoch"), _choice(row["source"], TRACKS, "clock.source"))
        if scope in clocks:
            raise ValueError("duplicate recording clock")
        origin = _number(row["origin_ms"], "clock.origin_ms")
        duration = _number(row["duration_ms"], "clock.duration_ms", minimum=1)
        if origin + duration > MAX_MS:
            raise ValueError("invalid recording clock bounds")
        clocks[scope] = (origin, duration)
    if not clocks:
        raise ValueError("at least one recording clock required")
    for source in TRACKS:
        windows = sorted((origin, origin + length) for (_, track), (origin, length) in clocks.items()
                         if track == source)
        if any(start < previous_end for (_, previous_end), (start, _) in zip(windows, windows[1:])):
            raise ValueError("same-track epochs have overlapping clock bounds")
    return clocks


def _span(row, clocks, *, reference=False):
    _schema(row, {"epoch", "source", "speaker", "start_ms", "end_ms"},
            optional=("quality",) if reference else (), at="span")
    scope = (_id(row["epoch"], "span.epoch"), _choice(row["source"], TRACKS, "span.source"))
    start = _number(row["start_ms"], "span.start_ms")
    end = _number(row["end_ms"], "span.end_ms")
    if scope not in clocks or not start < end <= clocks[scope][1]:
        raise ValueError("invalid span clock bounds")
    return Span(scope, start, end, _id(row["speaker"], "span.speaker"),
                _choice(row.get("quality", "speech"), QUALITIES, "span.quality"))


def _exposure(row, clocks, enrolled):
    _schema(row, {"anchor", "person", "shown_ms", "hidden_ms", "input_through_ms", "level"}, at="exposure")
    anchor = _span(row["anchor"], clocks)
    person = _id(row["person"], "exposure.person")
    shown = _number(row["shown_ms"], "exposure.shown_ms")
    hidden = _number(row["hidden_ms"], "exposure.hidden_ms")
    latest_input = _number(row["input_through_ms"], "exposure.input_through_ms")
    if not clocks[anchor.scope][0] + anchor.end <= latest_input <= shown:
        raise ValueError("look-ahead: an exposure used a capture range before its declared availability")
    if shown >= hidden:
        raise ValueError("invalid half-open exposure interval")
    if person not in enrolled:
        raise ValueError("system exposure must refer to a frozen enrolled identity")
    return Exposure(anchor, person, shown, hidden, _choice(row["level"], {"suggested", "automatic"}, "exposure.level"))


def _pairs(intervals, *, masks=()):
    """Yield half-open intervals and labels active during each; no time rounding."""
    boundaries = defaultdict(list)
    for start, end, label in intervals:
        boundaries[start].append((label, 1))
        boundaries[end].append((label, -1))
    for start, end in masks:
        boundaries[start].append((None, 1))
        boundaries[end].append((None, -1))
    active = Counter()
    previous = None
    for pos, deltas in sorted(boundaries.items()):
        if previous is not None and previous < pos and not active[None]:
            yield previous, pos, {k for k, count in active.items() if k is not None and count}
        for key, delta in deltas:
            active[key] += delta
            if active[key] == 0:
                del active[key]
        previous = pos


def _merged_ranges(ranges):
    out = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


def _maximum_assignment(weights):
    """Maximum overlap, using one bipartite identity mapping for the meeting.

    The shortest augmenting path algorithm is cubic in the number of groups,
    rather than enumerating speaker permutations. Dummy rows allow omissions.
    """
    refs = sorted({r for r, _ in weights})
    hyps = sorted({h for _, h in weights})
    n = max(len(refs), len(hyps))
    if not n:
        return {}
    cap = max(weights.values())
    costs = [[cap - weights.get((r, h), 0) for h in hyps + [None] * (n - len(hyps))]
             for r in refs + [None] * (n - len(refs))]
    u, v, p, way = ([0] * (n + 1) for _ in range(4))
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        distance, used = [math.inf] * (n + 1), [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta, j1 = math.inf, 0
            for j in range(1, n + 1):
                if used[j]:
                    continue
                cost = costs[i0 - 1][j - 1] - u[i0] - v[j]
                if cost < distance[j]:
                    distance[j], way[j] = cost, j0
                if distance[j] < delta:
                    delta, j1 = distance[j], j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    distance[j] -= delta
            j0 = j1
            if not p[j0]:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    return {hyp: refs[p[i] - 1] for i, hyp in enumerate(hyps, 1) if 1 <= p[i] <= len(refs)}


def _reference_by_scope(reference):
    rows = defaultdict(list)
    for span in reference:
        rows[span.scope].append(span)
    return rows


def _clean_intervals(reference, clocks):
    intervals = []
    for scope, rows in _reference_by_scope(reference).items():
        origin, _ = clocks[scope]
        masks = [(s.start, s.end) for s in rows if s.quality in {"unscored", "gap"}]
        for start, end, speakers in _pairs(((s.start, s.end, s.label) for s in rows if s.quality == "speech"),
                                            masks=masks):
            intervals.extend((origin + start, origin + end, speaker) for speaker in speakers)
    return intervals


def _diarization(reference, hypothesis, clocks, *, nonoverlap=False):
    refs, hyps = _reference_by_scope(reference), _reference_by_scope(hypothesis)
    totals = Counter()
    weights = Counter()
    scored = []
    overlap = ([(start, end) for start, end, active in _pairs(_clean_intervals(reference, clocks))
                if len(active) > 1] if nonoverlap else [])
    for scope in refs.keys() | hyps.keys():
        rs, hs = refs[scope], hyps[scope]
        origin, duration = clocks[scope]
        masks = [(s.start, s.end) for s in rs if s.quality in {"gap", "unscored"}]
        masks.extend((max(0, start - origin), min(duration, end - origin))
                     for start, end in overlap if end > origin and start < origin + duration)
        totals["unscored_ms"] += sum(b-a for a,b in _merged_ranges(masks))
        for start, end, labels in _pairs(
            [(s.start, s.end, (0, s.label)) for s in rs if s.quality == "speech"] +
            [(s.start, s.end, (1, s.label)) for s in hs],
            masks=masks,
        ):
            r = {label for side, label in labels if side == 0}
            h = {label for side, label in labels if side == 1}
            size = end - start
            for a in r:
                for b in h:
                    weights[a, b] += size
            scored.append((size, r, h))
    mapping = _maximum_assignment(weights)
    for size, r, h in scored:
        correct = sum(mapping.get(label) in r for label in h)
        totals["reference_ms"] += size * len(r)
        totals["miss_ms"] += size * max(0, len(r) - len(h))
        totals["false_alarm_ms"] += size * max(0, len(h) - len(r))
        totals["confused_ms"] += size * (min(len(r), len(h)) - correct)
    return totals


def _aggregate_diarization(scores):
    def public(score):
        terms = ("miss_ms", "false_alarm_ms", "confused_ms")
        return {**{k:score[k] for k in (*terms, "reference_ms", "unscored_ms")},
                **_fraction(sum(score[k] for k in terms), score["reference_ms"])}
    whole = Counter()
    for score in scores:
        whole.update(score)
    groups = [public(row) for row in scores]
    rates = [row["rate"] for row in groups if row["rate"] is not None]
    return {"weighted": public(whole), "meeting_mean": sum(rates) / len(rates) if rates else None,
            "meetings_with_reference": len(rates)}


def _anchor_owner(exposure, reference_by_scope):
    anchor = exposure.anchor
    covered, labels = [], set()
    for ref in reference_by_scope.get(anchor.scope, ()):
        start, end = max(anchor.start, ref.start), min(anchor.end, ref.end)
        if start >= end or ref.quality == "echo":
            continue
        if ref.quality != "speech":
            return None
        labels.add(ref.label)
        covered.append((start, end))
    if len(labels) != 1 or _merged_ranges(covered) != [(anchor.start, anchor.end)]:
        return None
    return next(iter(labels))


def _first_ready(turns, *, samples=8000, minimum_turns=2):
    prior = 0
    for i, (start, end) in enumerate(turns, 1):
        if i >= minimum_turns and prior + end - start >= samples:
            return start + max(0, samples - prior)
        prior += end - start
    return None


def _identity(reference, exposures, clocks, enrolled):
    refs = _reference_by_scope(reference)
    present = {s.label for s in reference if s.quality == "speech"}
    turns = defaultdict(list)
    for start, end, active in _pairs(_clean_intervals(reference, clocks)):
        if len(active) == 1:
            turns[next(iter(active))].append((start, end))
    turns = {label: _merged_ranges(ranges) for label, ranges in turns.items()}
    ready = {label: _first_ready(turns.get(label, ())) for label in present}
    trials = {label for label in enrolled & present if ready[label] is not None}
    unknown = present - enrolled
    by_person = defaultdict(list)
    totals = Counter(effective_known=len(trials), unknown=len(unknown), present=len(present))
    for exposure in sorted(exposures, key=lambda e: e.shown):
        target = _anchor_owner(exposure, refs)
        if exposure.person not in present:
            totals["absent_name_exposures"] += 1
        if target is None:
            totals["unsafe_name_exposures"] += 1
            totals["unsafe_auto_exposures"] += exposure.level == "automatic"
        else:
            by_person[target].append(exposure)
    for person, shows in by_person.items():
        automatic = [e for e in shows if e.level == "automatic"]
        known = person in trials
        if person in unknown:
            totals["unknown_name_errors"] += 1
            totals["unknown_auto_errors"] += bool(automatic)
        for mode, names in (("suggestion", shows), ("automatic", automatic)):
            if not names:
                continue
            correct = all(e.person == person for e in names)
            totals[mode + "_displayed"] += 1
            totals[mode + "_correct"] += correct
            totals[mode + "_known_correct"] += correct and known
            if correct and known:
                wall_limit = ready[person] + 10_000
                audio_limit = _first_ready(turns[person], samples=20_000, minimum_turns=1)
                limit = min(audio_limit, wall_limit) if audio_limit is not None else wall_limit
                def stable_while_speaking(exposure):
                    return exposure.shown <= limit and (
                        exposure.hidden - exposure.shown >= 3000
                        or any(start <= exposure.shown < end <= exposure.hidden for start, end in turns[person])
                    )
                stable = any(stable_while_speaking(exposure) for exposure in names)
                totals[mode + "_on_time"] += stable
    return totals


def _identity_metrics(totals):
    return {
        "known_suggestion_recall": _fraction(totals["suggestion_known_correct"], totals["effective_known"]),
        "suggestion_precision": _fraction(totals["suggestion_correct"], totals["suggestion_displayed"]),
        "known_automatic_recall": _fraction(totals["automatic_known_correct"], totals["effective_known"]),
        "automatic_precision": _fraction(totals["automatic_correct"], totals["automatic_displayed"]),
        "unknown_suggestion_error": _fraction(totals["unknown_name_errors"], totals["unknown"]),
        "unknown_automatic_error": _fraction(totals["unknown_auto_errors"], totals["unknown"]),
        "stable_suggestion_on_time": _fraction(totals["suggestion_on_time"], totals["effective_known"]),
        "stable_automatic_on_time": _fraction(totals["automatic_on_time"], totals["effective_known"]),
        "absent_name_exposures": totals["absent_name_exposures"],
        "unsafe_name_exposures": totals["unsafe_name_exposures"],
        "unsafe_auto_exposures": totals["unsafe_auto_exposures"],
        "referenced_person_meetings": totals["present"],
    }


def evaluate(value):
    _schema(value, {"schema", "evidence", "config", "recordings", "enrollment", "runs"}, at="experiment")
    if type(value["schema"]) is not int or value["schema"] != 1:
        raise ValueError("unsupported schema")
    evidence = _choice(value["evidence"], {"synthetic", "authorized-human-annotations"}, "evidence")
    config = _schema(value["config"], {"model", "weights_sha256", "preprocessing", "policy"}, at="config")
    for key in ("model", "preprocessing", "policy"):
        _id(config[key], "config." + key)
    _digest(config["weights_sha256"])
    records, enrollment = _manifest(value)
    runs_seen = set()
    anonymous_routes = ("online", "offline", "online_nonoverlap", "offline_nonoverlap")
    anon = defaultdict(list)
    named = defaultdict(Counter)
    strata = defaultdict(lambda: (defaultdict(list), defaultdict(Counter)))
    for row in _array(value["runs"], "runs", limit=4096):
        _schema(row, {"meeting", "clocks", "reference", "online", "offline", "manual", "pipeline"}, at="run")
        meeting = _id(row["meeting"], "run.meeting")
        record = records.get(meeting)
        if not record or record["step"] not in {"blind", "live"} or meeting in runs_seen:
            raise ValueError("a run must refer once to a declared blind or live meeting")
        runs_seen.add(meeting)
        if any(records[mid]["order"] >= record["order"] for sources in enrollment.values() for mid in sources):
            raise ValueError("enrollment must be strictly before evaluated blind and live meetings")
        key = record["step"] + ":" + record["scene"]
        s_anon, s_named = strata[key]
        clocks = _clocks(row["clocks"])
        reference = [_span(s, clocks, reference=True) for s in _array(row["reference"], "reference")]
        registered = set(enrollment)
        if len({s.label for s in reference}) > MAX_ANONYMOUS_LABELS:
            raise ValueError("reference speaker cap exceeded")
        for mode in ("online", "offline"):
            hyp = [_span(s, clocks) for s in _array(row[mode], mode)]
            if len({s.label for s in hyp}) > MAX_ANONYMOUS_LABELS:
                raise ValueError("anonymous speaker cap exceeded")
            for nonoverlap in (False, True):
                mode_key = mode + "_nonoverlap" if nonoverlap else mode
                scores = _diarization(reference, hyp, clocks, nonoverlap=nonoverlap)
                anon[mode_key].append(scores)
                s_anon[mode_key].append(scores)
        for route in ("manual", "pipeline"):
            shows = [_exposure(x, clocks, registered) for x in _array(row[route], route)]
            counts = _identity(reference, shows, clocks, registered)
            named[route].update(counts)
            s_named[route].update(counts)
    return {
        "schema": 1,
        "evidence": evidence,
        "active_config": dict(config),
        "meetings": len(runs_seen),
        "diarization": {mode: _aggregate_diarization(anon[mode]) for mode in anonymous_routes},
        "identity": {route: _identity_metrics(named[route]) for route in ("manual", "pipeline")},
        "strata": {key: {"diarization": {k: _aggregate_diarization(v) for k, v in sa.items()},
                         "identity": {k: _identity_metrics(v) for k, v in sn.items()}}
                    for key, (sa, sn) in sorted(strata.items())},
        "g0": {"result": "not_validated",
               "required_external_evidence": ["A31 exact model implementation parity",
                                               "A32 actual archive codec and independent query session receipts",
                                               "A33 calibrated dual-track and real Chinese speech",
                                               "independent authorized meeting sample sizes and engineering budget"]},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("annotations", type=Path, help="Local JSON of anonymous, authorized annotations only")
    args = parser.parse_args()
    try:
        with args.annotations.open("rb") as stream:
            raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("annotation file is too large")
        def object_without_duplicate_fields(pairs):
            out = dict(pairs)
            if len(out) != len(pairs):
                raise ValueError("duplicate JSON field")
            return out
        result = evaluate(json.loads(raw, object_pairs_hook=object_without_duplicate_fields))
    except (OSError, ValueError, RecursionError) as exc:
        # Do not echo paths, pseudonyms, audio or arbitrary JSON in diagnostics.
        parser.error(str(exc) if type(exc) is ValueError else "could not read annotation manifest")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
