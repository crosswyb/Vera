#!/usr/bin/env python3
"""Score locally prepared speaker annotations, not audio or biometric templates.

The manifest must be prepared separately under the permitted recording purpose.
This tool never opens audio, credentials, model assets or application databases;
it cannot certify that two codecs really derived from the claimed recording.
Only frozen, pseudonymous time annotations and bounded scoring inputs are read.
"""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import math
from fractions import Fraction
from pathlib import Path
import random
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
        _schema(row, {"id", "family", "digest", "step", "order", "scene"},
                optional=("device_condition", "development_people"), at="recording")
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
        condition = _choice(row.get("device_condition", "unspecified"),
                            {"baseline", "changed", "unspecified"}, "recording.device_condition")
        cohort = None
        if "development_people" in row:
            if step != "development":
                raise ValueError("development roster belongs only to calibration")
            roster = [_id(p, "development.person") for p in _array(row["development_people"], "development roster", limit=4096)]
            if len(set(roster)) != len(roster):
                raise ValueError("duplicate development person")
            cohort = set(roster)
        records[key] = {"order": order, "step": step, "scene": scene, "device_condition": condition,
                        "development_people": cohort}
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
    calibration_orders = [r["order"] for r in records.values() if r["step"] == "development"]
    tested_orders = [r["order"] for r in records.values() if r["step"] in {"blind", "live"}]
    if calibration_orders and tested_orders and max(calibration_orders) >= min(tested_orders):
        raise ValueError("development must end before the first scored meeting in this frozen round")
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
    _schema(row, {"anchor", "person", "shown_ms", "hidden_ms", "input_through_ms", "level"},
            optional=("phase",), at="exposure")
    _choice(row.get("phase", "live-untouched"), {"live-untouched"}, "predictions must precede human corrections")
    anchor = _span(row["anchor"], clocks)
    person = _id(row["person"], "exposure.person")
    shown = _number(row["shown_ms"], "exposure.shown_ms")
    hidden = _number(row["hidden_ms"], "exposure.hidden_ms")
    latest_input = _number(row["input_through_ms"], "exposure.input_through_ms")
    if not clocks[anchor.scope][0] + anchor.end <= latest_input <= shown:
        raise ValueError("look-ahead: an exposure used a capture range before its declared availability")
    if shown >= hidden or hidden > max(origin + length for origin, length in clocks.values()):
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


def _diarization(reference, hypothesis, clocks, *, nonoverlap=False, mapping=None):
    refs, hyps = _reference_by_scope(reference), _reference_by_scope(hypothesis)
    totals = Counter()
    weights = Counter()
    scored = []
    overlap = ([(start, end) for start, end, active in _pairs(_clean_intervals(reference, clocks))
                if len(active) > 1] if nonoverlap else [])
    for scope in clocks:
        rs, hs = refs[scope], hyps[scope]
        origin, duration = clocks[scope]
        annotations = [(s.start, s.end) for s in rs if s.quality == "unscored"]
        gaps = [(s.start, s.end) for s in rs if s.quality == "gap"]
        masks = annotations + gaps
        totals["unresolved_annotation_track_ms"] += _duration(annotations)
        totals["capture_gap_track_ms"] += _duration(gaps)
        totals["capture_gap_or_unresolved_track_ms"] += _duration(masks)
        totals["observed_track_ms"] += duration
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
            if mapping is None:
                for a in r:
                    for b in h:
                        weights[a, b] += size
            scored.append((size, r, h))
    if mapping is None:
        mapping = _maximum_assignment(weights)
    for size, r, h in scored:
        correct = sum(mapping.get(label) in r for label in h)
        totals["reference_ms"] += size * len(r)
        totals["miss_ms"] += size * max(0, len(r) - len(h))
        totals["false_alarm_ms"] += size * max(0, len(h) - len(r))
        totals["confused_ms"] += size * (min(len(r), len(h)) - correct)
    return totals, mapping


def _aggregate_diarization(scores):
    def public(score):
        terms = ("miss_ms", "false_alarm_ms", "confused_ms")
        return {**{k:score[k] for k in (*terms, "reference_ms", "unscored_ms", "unresolved_annotation_track_ms",
                                              "capture_gap_track_ms", "capture_gap_or_unresolved_track_ms", "observed_track_ms")},
                **_fraction(sum(score[k] for k in terms), score["reference_ms"])}
    whole = Counter()
    for score in scores:
        whole.update(score)
    groups = [public(row) for row in scores]
    rates = [row["rate"] for row in groups if row["rate"] is not None]
    return {"weighted": public(whole), "meeting_mean": sum(rates) / len(rates) if rates else None,
            "meetings_with_reference": len(rates)}


def _anchor_index(reference):
    """Split reference once, not a full annotation scan for every UI event."""
    index = {}
    for scope, rows in _reference_by_scope(reference).items():
        times = []
        for start, end, active in _pairs((r.start, r.end, (r.quality, r.label)) for r in rows):
            speakers = {person for quality, person in active if quality == "speech"}
            if any(quality in {"gap", "unscored"} for quality, _ in active):
                status, owner = "unresolved", None
            elif len(speakers) > 1:
                status, owner = "mixed_or_overlapping", None
            elif len(speakers) == 1:
                status, owner = "speech", next(iter(speakers))
            else:
                continue
            if times and times[-1][1] == start and times[-1][2:] == (status, owner):
                times[-1] = (times[-1][0], end, status, owner)
            else:
                times.append((start, end, status, owner))
        index[scope] = ([row[0] for row in times], times)
    return index


def _anchor_owner(exposure, index):
    anchor = exposure.anchor
    starts, times = index.get(anchor.scope, ([], []))
    i = max(0, bisect_right(starts, anchor.start) - 1)
    covered, labels = 0, set()
    while i < len(times) and times[i][0] < anchor.end:
        start, end, status, owner = times[i]
        size = min(end, anchor.end) - max(start, anchor.start)
        if size > 0:
            if status != "speech":
                return None, status
            covered += size
            labels.add(owner)
        i += 1
    if not labels:
        return None, "no_reference_speech"
    if len(labels) != 1:
        return None, "mixed_or_overlapping"
    if covered != anchor.end - anchor.start:
        return None, "partial_reference"
    return next(iter(labels)), None


def _first_ready(clean_ranges, turn_starts, *, samples=8000, minimum_turns=2):
    prior = 0
    genuine_turns = set()
    for start, end in clean_ranges:
        # Removing overlap/gaps can split one uninterrupted reference turn
        # into two clean ranges. Do not promote that to a second utterance.
        genuine_turns.add(bisect_right(turn_starts, start) - 1)
        if len(genuine_turns) >= minimum_turns and prior + end - start >= samples:
            return start + max(1, samples - prior)
        prior += end - start
    return None


def _duration(ranges):
    return sum(end - start for start, end in _merged_ranges(ranges))


def _outside_masks(start, end, mask):
    if not mask:
        yield start, end
        return
    starts, ranges = mask
    index = max(0, bisect_right(starts, start) - 1)
    while index < len(ranges) and start < end:
        lo, hi = ranges[index]
        if lo >= end:
            break
        if lo > start:
            yield start, lo
        start = max(start, hi)
        index += 1
    if start < end:
        yield start, end


def _automatic_durations(person, exposures, origin_by_scope, clear_turns, unsafe_masks):
    # Count source person-time, not UI dwell time. Distinct appearances of the
    # same anchor do not generate more audio. If any automatic revision named
    # somebody else, that interval stays wrong even after a correction.
    intervals = [(lo, hi, "clear") for lo, hi in clear_turns]
    for show in exposures:
        if show.level != "automatic":
            continue
        origin = origin_by_scope[show.anchor.scope][0]
        name = "right" if show.person == person else "wrong"
        # When an ambiguous automatic anchor also covers these same source
        # milliseconds, they enter unresolved once, not both right and unknown.
        for start, end in _outside_masks(show.anchor.start, show.anchor.end, unsafe_masks.get(show.anchor.scope)):
            intervals.append((origin + start, origin + end, name))
    counts = Counter()
    for lo, hi, active in _pairs(intervals):
        milliseconds = hi - lo
        if "wrong" in active:
            counts["auto_wrong_ms"] += milliseconds
        elif "right" in active:
            counts["auto_correct_ms"] += milliseconds
            if "clear" in active:
                counts["covered_clear_ms"] += milliseconds
        elif "clear" in active:
            counts["auto_uncovered_clear_ms"] += milliseconds
    return counts


def _identity(reference, exposures, clocks, enrolled, absent):
    refs = _anchor_index(reference)
    clean = _clean_intervals(reference, clocks)
    present = {label for _, _, label in clean}
    independent = defaultdict(list)
    for start, end, active in _pairs(clean):
        if len(active) == 1:
            independent[next(iter(active))].append((start, end))
    turns = {label: _merged_ranges(ranges) for label, ranges in independent.items()}
    original = defaultdict(list)
    for s in reference:
        if s.quality == "speech":
            origin = clocks[s.scope][0]
            original[s.label].append((origin + s.start, origin + s.end))
    turn_starts = {p: [lo for lo, _ in _merged_ranges(v)] for p, v in original.items()}
    ready = {p: _first_ready(turns.get(p, ()), turn_starts[p]) for p in present}
    trials = {label for label in enrolled & present if ready[label] is not None}
    unknown = present - enrolled
    comparable_unknown = {label for label in unknown if ready[label] is not None}
    by_person = defaultdict(list)
    unsafe_auto = defaultdict(list)
    absent_names = set()
    absent_auto_names = set()
    wrong_wall = defaultdict(list)
    totals = Counter(effective_known=len(trials), unknown=len(unknown), present=len(present),
                     evaluated_meetings=1, rosters_checked=int(absent is not None),
                     comparable_unknown=len(comparable_unknown), short_known=len(present & enrolled - trials))
    for exposure in sorted(exposures, key=lambda e: e.shown):
        target, reason = _anchor_owner(exposure, refs)
        auto = exposure.level == "automatic"
        if exposure.person not in present:
            totals["name_has_no_reference_speech"] += 1
        if absent is not None and exposure.person in absent:
            totals["absent_name_exposures"] += 1
            absent_names.add(exposure.person)
            if auto:
                totals["absent_auto_exposures"] += 1
                absent_auto_names.add(exposure.person)
        if target is None:
            totals["unsafe_name_exposures"] += 1
            if auto:
                totals["unsafe_auto_exposures"] += 1
                totals["unsafe_auto_" + reason] += 1
                unsafe_auto[exposure.anchor.scope].append((exposure.anchor.start, exposure.anchor.end))
        else:
            by_person[target].append(exposure)
            if target != exposure.person:
                wrong_wall[target].append((exposure.shown, exposure.hidden))
    totals["absent_names"] = len(absent_names)
    totals["absent_auto_names"] = len(absent_auto_names)
    unsafe_ranges = {scope: _merged_ranges(ranges) for scope, ranges in unsafe_auto.items()}
    unsafe_masks = {scope: ([lo for lo, _ in ranges], ranges) for scope, ranges in unsafe_ranges.items()}
    totals["auto_unresolved_ms"] = sum(sum(hi - lo for lo, hi in ranges) for ranges in unsafe_ranges.values())
    totals["wrong_name_visible_ms"] = sum(_duration(v) for v in wrong_wall.values())
    person_rows = []
    for person in sorted(present):
        shows = by_person[person]
        automatic = [e for e in shows if e.level == "automatic"]
        known = person in trials
        if person in unknown and shows:
            totals["unknown_name_errors"] += 1
            totals["unknown_auto_errors"] += bool(automatic)
            if person in comparable_unknown:
                totals["comparable_unknown_name_errors"] += 1
                totals["comparable_unknown_auto_errors"] += bool(automatic)
        clear_turns = turns.get(person, ())
        profile = {"person": person,
                   "class": "effective_known" if known else "short_known" if person in enrolled else
                   "comparable_unknown" if person in comparable_unknown else "short_unknown",
                   "clear_ms": _duration(clear_turns),
                   "eligible_after_wall_ms": ready[person],
                   "suggestion": None, "automatic": None}
        duration = _automatic_durations(person, automatic, clocks, clear_turns, unsafe_masks)
        totals.update(duration)
        profile.update({name: duration[name] for name in
                        ("auto_correct_ms", "auto_wrong_ms", "auto_uncovered_clear_ms", "covered_clear_ms")})
        person_rows.append(profile)
        if person in unknown:
            totals["unknown_auto_wrong_ms"] += duration["auto_wrong_ms"]
        if known:
            totals["known_auto_rejected"] += not automatic
            totals["known_auto_wrong"] += any(e.person != person for e in automatic)
            totals["coverage_sum"] += Fraction(duration["covered_clear_ms"], _duration(clear_turns))
        elif person in enrolled:
            totals["short_known_wrong_events"] += sum(e.person != person for e in shows)
        for mode, names in (("suggestion", shows), ("automatic", automatic)):
            if not names:
                continue
            correct = all(e.person == person for e in names)
            profile[mode] = {"always_correct": correct, "stable_latency_wall_ms": None,
                             "stable_latency_voice_ms": None, "on_time": False}
            totals[mode + "_displayed"] += 1
            totals[mode + "_correct"] += correct
            totals[mode + "_known_correct"] += correct and known
            if correct and known:
                wall_limit = ready[person] + 10_000

                def stable(exposure):
                    if exposure.hidden - exposure.shown >= 3000:
                        return True
                    origin = clocks[exposure.anchor.scope][0]
                    anchor_end = origin + exposure.anchor.end
                    # The short display can reach the end of *its own* turn.
                    # An unrelated later turn ending during display is not enough.
                    return any(start < anchor_end <= exposure.shown < end <= exposure.hidden
                               for start, end in clear_turns)

                first = next((e for e in names if stable(e)), None)
                if first is not None:
                    accumulated = sum(max(0, min(end, first.shown) - start) for start, end in clear_turns)
                    on_time = first.shown <= wall_limit and accumulated <= 20_000
                    profile[mode].update(stable_latency_wall_ms=first.shown - turn_starts[person][0],
                                         stable_latency_voice_ms=accumulated, on_time=on_time)
                    totals[mode + "_on_time"] += on_time
    return totals, trials, unknown, person_rows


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
        "automatic_precision_person_ms": _fraction(totals["auto_correct_ms"],
            totals["auto_correct_ms"] + totals["auto_wrong_ms"] + totals["auto_unresolved_ms"]),
        "mean_known_clear_coverage": _fraction(float(totals["coverage_sum"]), totals["effective_known"]),
        "known_wrong_automatic": _fraction(totals["known_auto_wrong"], totals["effective_known"]),
        "known_rejected_automatic": _fraction(totals["known_auto_rejected"], totals["effective_known"]),
        "comparable_unknown_suggestion_error": _fraction(totals["comparable_unknown_name_errors"], totals["comparable_unknown"]),
        "comparable_unknown_automatic_error": _fraction(totals["comparable_unknown_auto_errors"], totals["comparable_unknown"]),
        "auto_correct_ms": totals["auto_correct_ms"],
        "auto_wrong_ms": totals["auto_wrong_ms"],
        "auto_unresolved_ms": totals["auto_unresolved_ms"],
        "auto_uncovered_clear_ms": totals["auto_uncovered_clear_ms"],
        "unknown_auto_wrong_ms": totals["unknown_auto_wrong_ms"],
        "wrong_name_visible_person_ms": totals["wrong_name_visible_ms"],
        "short_known": totals["short_known"],
        "short_known_wrong_events": totals["short_known_wrong_events"],
        "names_with_no_reference_speech_events": totals["name_has_no_reference_speech"],
        "attendance_roster_coverage": _fraction(totals["rosters_checked"], totals["evaluated_meetings"]),
        "absent_nominated_person_meetings": totals["absent_names"] if totals["rosters_checked"] else None,
        "absent_auto_person_meetings": totals["absent_auto_names"] if totals["rosters_checked"] else None,
        "absent_auto_exposures": totals["absent_auto_exposures"] if totals["rosters_checked"] else None,
        "unsafe_auto_by_reason": {k: totals["unsafe_auto_" + k] for k in
            ("no_reference_speech", "mixed_or_overlapping", "partial_reference", "unresolved")},
        "absent_name_exposures": totals["absent_name_exposures"] if totals["rosters_checked"] else None,
        "unsafe_name_exposures": totals["unsafe_name_exposures"],
        "unsafe_auto_exposures": totals["unsafe_auto_exposures"],
        "referenced_person_meetings": totals["present"],
    }


def _stratified_identity(meetings):
    groups = defaultdict(list)
    for m in meetings:
        groups["overall"].append(m)
        for axis, val in (("scene", m["scene"]), ("phase", m["step"]), ("device", m["device_condition"]),
                          ("library_size", m["library_size"]), ("scorable_people", m["identity"]["pipeline"]["present"]),
                          ("overlap", m["has_overlap"])):
            groups[f"{axis}:{val}"].append(m)
    output = {}
    for key, rows in sorted(groups.items()):
        report = {"meetings": len(rows), "distinct_effective_known": len(set().union(*(m["known_ids"] for m in rows))),
                  "distinct_unknown": len(set().union(*(m["unknown_ids"] for m in rows)))}
        for route in ("manual", "pipeline"):
            total = Counter()
            per_meeting = defaultdict(list)
            for row in rows:
                counts = row["identity"][route]
                total.update(counts)
                for name, result in _identity_metrics(counts).items():
                    if isinstance(result, dict) and result.get("rate") is not None:
                        per_meeting[name].append(result["rate"])
            report[route] = {"pooled": _identity_metrics(total), "meeting_means": {
                name: {"rate": sum(values) / len(values), "meetings_with_denominator": len(values)}
                for name, values in per_meeting.items()}}
        output[key] = report
    return output


def _cluster_sensitivity(meetings):
    # Pigeonhole bootstrap: draw equally many meetings, then people, with
    # replacement. Preserve each person/meeting crossing and its denominator.
    # Descriptive only; all-zero stranger errors do not identify a 0% bound.
    data = defaultdict(list)
    for m in sorted(meetings, key=lambda m: m["id"]):
        for row in m["person_trials"]["pipeline"]:
            p = row["person"]
            automatic = row["automatic"]
            if row["class"] == "effective_known":
                data["known_automatic_recall"].append((m["id"], p, int(bool(automatic and automatic["always_correct"]))))
                data["mean_known_clear_coverage"].append((m["id"], p, row["covered_clear_ms"] / row["clear_ms"]))
            if automatic:
                data["automatic_precision_person"].append((m["id"], p, int(automatic["always_correct"])))
            if row["class"] in {"short_unknown", "comparable_unknown"}:
                data["unknown_automatic_error"].append((m["id"], p, int(bool(automatic))))
    results = {}
    for metric in ("known_automatic_recall", "mean_known_clear_coverage",
                   "automatic_precision_person", "unknown_automatic_error"):
        values = data[metric]
        meetings_for_metric = sorted({m for m, _, _ in values})
        people = sorted({p for _, p, _ in values})
        detail = {"meetings": len(meetings_for_metric), "people": len(people), "person_meetings": len(values)}
        results[metric] = detail
        if min(len(meetings_for_metric), len(people)) < 2:
            detail["status"] = "insufficient_independent_clusters"
            continue
        if len({v for _, _, v in values}) == 1:
            detail["status"] = "no_observed_variation_not_a_population_bound"
            continue
        repeats = min(500, 2_000_000 // len(values))
        if repeats < 100:
            detail["status"] = "budget_insufficient_report_counts_only"
            continue
        rng = random.Random(1729)
        draws = []
        for _ in range(repeats):
            m_counts = Counter(rng.choices(meetings_for_metric, k=len(meetings_for_metric)))
            p_counts = Counter(rng.choices(people, k=len(people)))
            numerator = denominator = 0
            for m, p, val in values:
                weight = m_counts[m] * p_counts[p]
                numerator += weight * val
                denominator += weight
            if denominator:
                draws.append(numerator / denominator)
        detail["replicates"] = len(draws)
        if len(draws) < 100:
            detail["status"] = "insufficient_nonempty_resamples"
            continue
        draws.sort()
        detail.update(status="descriptive_only", lower=draws[math.floor(.025*(len(draws)-1))],
                      upper=draws[math.ceil(.975*(len(draws)-1))])
    return {"method": "two-way meeting/person cluster resampling, percentile 2.5%-97.5%, fixed seed 1729",
            "used_for_release": False, "metrics": results}


def _stage_screen(records, meetings, evidence):
    """A negative gate; claims in annotation JSON cannot authorize a product.

    Enrollment IDs, hashes, scene tags and the 'human' marker are declared by
    the caller. A separate authority must validate the frozen dataset, consent,
    exact build and independent receipts. There is no such verifier yet.
    """
    def pool(rows):
        total = Counter()
        for row in rows:
            total.update(row["identity"]["pipeline"])
        return total

    def rate(name, hit, total, threshold, *, above=True):
        if not total:
            status = "insufficient"
        else:
            observed = Fraction(hit) / total
            acceptable = observed >= threshold if above else observed <= threshold
            status = "passed" if acceptable else "failed"
        return {"criterion": name, "numerator": float(hit) if isinstance(hit, Fraction) else hit,
                "denominator": total, "threshold": str(threshold), "comparison": ">=" if above else "<=",
                "status": status}

    def minimum(name, actual, threshold):
        return {"criterion": name, "actual": actual, "minimum": threshold,
                "status": "passed" if actual >= threshold else "insufficient"}

    def maximum(name, actual, upper, eligible):
        return {"criterion": name, "actual": actual, "maximum": upper,
                "status": ("failed" if actual > upper else "passed" if eligible else "insufficient")}

    def suggestion(c):
        return [
            rate("known_suggestion_recall", c["suggestion_known_correct"], c["effective_known"], Fraction(4, 5)),
            rate("suggestion_precision", c["suggestion_correct"], c["suggestion_displayed"], Fraction(95, 100)),
            rate("unknown_wrong_suggestion", c["unknown_name_errors"], c["unknown"], Fraction(5, 100), above=False),
            rate("stable_suggestion_on_time", c["suggestion_on_time"], c["effective_known"], Fraction(75, 100)),
        ]

    def automatic(c):
        duration = c["auto_correct_ms"] + c["auto_wrong_ms"] + c["auto_unresolved_ms"]
        return [
            rate("automatic_precision_person", c["automatic_correct"], c["automatic_displayed"], Fraction(99, 100)),
            rate("automatic_precision_person_ms", c["auto_correct_ms"], duration, Fraction(99, 100)),
            rate("known_automatic_recall", c["automatic_known_correct"], c["effective_known"], Fraction(75, 100)),
            rate("stable_automatic_on_time", c["automatic_on_time"], c["effective_known"], Fraction(70, 100)),
            rate("mean_per_known_clear_coverage", c["coverage_sum"], c["effective_known"], Fraction(65, 100)),
            maximum("unknown_automatic_errors", c["unknown_auto_errors"], 0, c["unknown"]),
            maximum("absent_automatic_exposures", c["absent_auto_exposures"], 0,
                    c["evaluated_meetings"] and c["rosters_checked"] == c["evaluated_meetings"]),
            maximum("unattributable_automatic_exposures", c["unsafe_auto_exposures"], 0, c["present"]),
        ]

    def prefix(checks, label):
        return [{**c, "scope": label} for c in checks]

    def summarize(checks, external):
        missing = ["independent consent, annotation audit, split/date lineage and no retuning",
                   "trusted approval for this exact candidate, model, preprocessing, policy and dataset",
                   *external]
        if evidence == "synthetic":
            missing.insert(0, "synthetic fixtures are not human product evidence")
        # No artifact in this schema is an independently authenticated release
        # decision. A caller-provided key, boolean, hash or signature is not one.
        observed_failure = any(c["status"] == "failed" for c in checks)
        return {"result": "failed" if observed_failure and evidence != "synthetic" else "insufficient",
                "checks": checks, "missing_external_evidence": missing}

    def clear_population(rows):
        return [m for m in rows if m["identity"]["pipeline"]["present"]]

    all_rows = clear_population(meetings)
    field = [m for m in all_rows if m["step"] == "live"]
    c, live = pool(all_rows), pool(field)
    # Include silent/unresolved runs in safety counts; they cannot contribute
    # to minimum meeting samples but their automatic hallucinations still count.
    c_all = pool(meetings)
    zero_unknown = [m for m in all_rows if m["known_present"] == 0]
    g0 = [
        minimum("registrations", sum(r["step"] == "enrollment" for r in records.values()), 1),
        minimum("development_meetings", sum(r["step"] == "development" for r in records.values()), 2),
        minimum("independent_query_meetings", len(all_rows), 4),
        minimum("known_person_meetings", c["effective_known"], 6),
        minimum("unknown_person_meetings", c["unknown"], 6),
        minimum("five_on_one_track", sum(m["five_same_track"] for m in all_rows), 1),
        minimum("unfamiliar_only_meetings", len(zero_unknown), 1),
        minimum("device_change_meetings", sum(m["device_condition"] == "changed" for m in all_rows), 1),
        minimum("three_known_two_unknown_with_two_correct_and_no_unknown_error", sum(
            m["known_present"] == 3 and len(m["unknown_ids"]) == 2 and
            m["identity"]["pipeline"]["suggestion_known_correct"] >= 2 and
            not m["identity"]["pipeline"]["unknown_name_errors"] for m in all_rows), 1),
        rate("known_correct_first_no_later_error", c["suggestion_known_correct"], c["effective_known"], Fraction(2, 3)),
        maximum("unknown_person_meetings_with_wrong_name", c["unknown_name_errors"], 1, c["unknown"]),
        maximum("unknown_only_wrong", pool(zero_unknown)["unknown_name_errors"], 0, zero_unknown),
        minimum("complete_attendance_rosters", sum(m["attendance_checked"] for m in meetings), max(1, len(meetings))),
        maximum("absent_name_exposures", c_all["absent_name_exposures"], 0,
                meetings and all(m["attendance_checked"] for m in meetings)),
    ]
    stages = {"G0": summarize(g0, ["A31 same-model reference parity", "A32 archived AAC against independent PCM query",
                                    "A33 dual-track bleed and five-person Chinese; error exemplars and licensed model"])}
    five = [m for m in all_rows if m["five_same_track"]]
    g1 = [minimum("meeting_count", len(all_rows), 6), minimum("five_same_track", len(five), 3),
          minimum("field_meetings", len(field), 2), minimum("source_scenes", len({m["scene"] for m in all_rows}), 3)]
    for mode, ceiling in (("online", Fraction(1, 4)), ("offline", Fraction(1, 5))):
        numbers = [m["der"][mode] for m in meetings]
        # False alarms in a silent run still enter the pooled numerator.
        numerator = lambda row: row["miss_ms"] + row["false_alarm_ms"] + row["confused_ms"]
        ratios = [Fraction(numerator(row), row["reference_ms"]) for row in numbers if row["reference_ms"]]
        g1 += [rate(mode + "_pooled_DER", sum(map(numerator, numbers)), sum(row["reference_ms"] for row in numbers),
                    ceiling, above=False),
               rate(mode + "_meeting_mean_DER", sum(ratios), len(ratios), ceiling, above=False)]
    for m in five:
        s = m["der"]["offline"]
        g1.append({**rate("five_person_offline_DER", numerator(s), s["reference_ms"], Fraction(3, 10),
                           above=False), "meeting": m["id"]})
    stages["G1"] = summarize(g1, ["Chinese, frozen no-correct-count, pause/resume, representative playback and 95% annotation coverage",
                                  "group count, corrected-name coverage/accuracy and timed five-person usability; A01-A09, A24-A30 and A33-A36/A39/A40"])
    g2 = [minimum("meeting_count", len(all_rows), 10), minimum("field_meetings", len(field), 3),
          minimum("known_person_meetings", c["effective_known"], 30),
          minimum("unknown_person_meetings", c["unknown"], 20),
          minimum("distinct_known", len(set().union(*(m["known_speakers"] for m in all_rows))), 8),
          minimum("distinct_unknown", len(set().union(*(m["unknown_ids"] for m in all_rows))), 10),
          minimum("five_on_one_track", len(five), 1), minimum("unknown_only", len(zero_unknown), 1),
          minimum("absent_registered_meeting", sum(bool(m["absences"]) for m in all_rows), 1),
          minimum("device_change", sum(m["device_condition"] == "changed" for m in all_rows), 1),
          minimum("field_known", live["effective_known"], 9), minimum("field_unknown", live["unknown"], 6),
          *prefix(suggestion(c_all), "all"), *prefix(suggestion(live), "live")]
    stages["G2"] = summarize(g2, ["verified G1; same-name/changed-device and five-person native onboarding, restart and timed operator effort",
                                  "G2 suggestion-only UI and frozen scope, A06/A10-A19, A32/A34/A35/A37/A41 and applicable regressions"])
    stages["G3"] = {"result": "insufficient", "scenes": {}, "missing_external_evidence": [
        "G2; authorization for a specific capture class, device range and library size; do not pool classes"]}
    for scene in sorted(SCENES):
        scene_all = [m for m in meetings if m["scene"] == scene]
        rows = clear_population(scene_all)
        scene_field = [m for m in scene_all if m["step"] == "live"]
        physical = clear_population(scene_field)
        s, f = pool(scene_all), pool(scene_field)
        checks = [minimum("complete_attendance_rosters", sum(m["attendance_checked"] for m in scene_all), max(1, len(scene_all))),
                  minimum("independent_meetings", len(rows), 30), minimum("field_meetings", len(physical), 10),
                  minimum("known_person_meetings", s["effective_known"], 90),
                  minimum("unknown_person_meetings", s["unknown"], 60),
                  minimum("comparable_unknown_person_meetings", s["comparable_unknown"], 40),
                  minimum("distinct_known", len(set().union(*(m["known_speakers"] for m in rows))), 15),
                  minimum("distinct_unknown", len(set().union(*(m["unknown_ids"] for m in rows))), 30),
                  minimum("five_same_track", sum(m["five_same_track"] for m in rows), 5),
                  minimum("all_unknown", sum(not m["known_present"] for m in rows), 3),
                  minimum("device_change", sum(m["device_condition"] == "changed" for m in rows), 5),
                  minimum("field_known", f["effective_known"], 30), minimum("field_unknown", f["unknown"], 20),
                  *prefix(suggestion(s) + automatic(s), "all"), *prefix(suggestion(f) + automatic(f), "live")]
        stages["G3"]["scenes"][scene] = summarize(checks, [
            "G2; blinded field-user/independent receipt, exact registry scope, frozen automatic policy, A15-A19 and applicable regressions",
            "inspection of any name reaching a responsible person or commitment; no unsafe automatic displays"])
    stages["G4"] = summarize([], ["30 blinded business questions (6 classes ×5); 10 authorized real-meeting examples",
                                  "15 answerable, 5 refuse, 5 disambiguate; exact source/version; >=90% answerable, zero wrong attribution, unauthorized or stale use",
                                  "A20-A23, A38/A39/A42-A44, withdrawal/export/isolation tests; automatic path separately when enabled"])
    return stages


def evaluate(value, *, include_person_trials=False, cluster_bootstrap=False):
    _schema(value, {"schema", "evidence", "config", "recordings", "enrollment", "runs"},
            optional=("candidate",), at="experiment")
    candidate = value.get("candidate")
    if "candidate" in value:
        _schema(candidate, {"commit", "version", "build"}, at="frozen candidate")
        if not isinstance(candidate["commit"], str) or not re.fullmatch(r"[0-9a-f]{40}", candidate["commit"]):
            raise ValueError("candidate must have a full lowercase git commit")
        if not isinstance(candidate["version"], str) or not re.fullmatch(r"\d{1,8}\.\d{1,8}\.\d{1,8}", candidate["version"], re.ASCII):
            raise ValueError("invalid candidate version")
        _number(candidate["build"], "candidate.build", minimum=1, maximum=2_147_483_647)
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
    meetings = []
    development = [r["development_people"] for r in records.values() if r["step"] == "development"]
    seen_in_development = set().union(*development) if development and all(v is not None for v in development) else None
    for row in _array(value["runs"], "runs", limit=4096):
        _schema(row, {"meeting", "clocks", "reference", "online", "offline", "manual", "pipeline"},
                optional=("attendance",), at="run")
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
        meeting_result = {"id": meeting, **record, "identity": {}, "der": {}, "known_ids": set(), "unknown_ids": set(),
                          "person_trials": {}}
        scorable_by_track = defaultdict(set)
        for scope, rows in _reference_by_scope(reference).items():
            scorable_by_track[scope[1]].update(p for _, _, p in _clean_intervals(rows, clocks))
        meeting_result["has_overlap"] = any(len(people) > 1 for _, _, people in _pairs(_clean_intervals(reference, clocks)))
        meeting_result["five_same_track"] = any(len(people) == 5 for people in scorable_by_track.values())
        active_tracks = {track for track, people in scorable_by_track.items() if people}
        expected_single_track = {"single": "microphone", "system": "system"}.get(record["scene"])
        if expected_single_track and active_tracks - {expected_single_track}:
            raise ValueError("scored reference track contradicts declared scene")
        if record["scene"] == "dual" and {track for _, track in clocks} != TRACKS:
            raise ValueError("dual scene requires both capture clocks")
        known_speakers = registered & set().union(*scorable_by_track.values())
        absent = None
        if "attendance" in row:
            # A silent attendee is not necessarily absent. Only a separately
            # checked full enrollment roster may label a nominee as absent.
            attendance = _schema(row["attendance"], {"enrolled_present", "enrolled_absent"}, at="attendance")
            def members(key):
                people = [_id(p, "attendance.person") for p in _array(attendance[key], key, limit=4096)]
                if len(people) != len(set(people)):
                    raise ValueError("duplicate enrollment in attendance")
                return set(people)
            seated, absent = members("enrolled_present"), members("enrolled_absent")
            if seated & absent or seated | absent != registered or not known_speakers <= seated:
                raise ValueError("attendance contradicts enrollment or reference speech")
        meeting_result["attendance_checked"] = absent is not None
        meeting_result["absences"] = len(absent) if absent is not None else None
        meeting_result["known_speakers"] = known_speakers
        meeting_result["known_present"] = len(known_speakers)
        meeting_result["library_size"] = len(registered)
        for mode in ("online", "offline"):
            hyp = [_span(s, clocks) for s in _array(row[mode], mode)]
            if len({s.label for s in hyp}) > MAX_ANONYMOUS_LABELS:
                raise ValueError("anonymous speaker cap exceeded")
            mapping = None
            for nonoverlap in (False, True):
                mode_key = mode + "_nonoverlap" if nonoverlap else mode
                scores, mapping = _diarization(reference, hyp, clocks, nonoverlap=nonoverlap, mapping=mapping)
                anon[mode_key].append(scores)
                s_anon[mode_key].append(scores)
                meeting_result["der"][mode_key] = scores
        for route in ("manual", "pipeline"):
            shows = [_exposure(x, clocks, registered) for x in _array(row[route], route)]
            counts, trials, unknown, person_rows = _identity(reference, shows, clocks, registered, absent)
            if include_person_trials or cluster_bootstrap:
                meeting_result["person_trials"][route] = person_rows
            meeting_result["identity"][route] = counts
            meeting_result["known_ids"] = trials
            meeting_result["unknown_ids"] = unknown
            named[route].update(counts)
            s_named[route].update(counts)
        meetings.append(meeting_result)
    if runs_seen != {key for key, record in records.items() if record["step"] in {"live", "blind"}}:
        raise ValueError("all declared evaluation meetings must have a run; do not omit failed meetings")
    return {
        "schema": 1,
        "evidence": evidence,
        "active_config": dict(config),
        "declared_candidate": dict(candidate) if candidate is not None else None,
        "release_authority": "not_configured; local annotations do not authorize any feature",

        "meetings": len(runs_seen),
        "diarization": {mode: _aggregate_diarization(anon[mode]) for mode in anonymous_routes},
        "identity": {route: _identity_metrics(named[route]) for route in ("manual", "pipeline")},
        "strata": {key: {"diarization": {k: _aggregate_diarization(v) for k, v in sa.items()},
                         "identity": {k: _identity_metrics(v) for k, v in sn.items()}}
                    for key, (sa, sn) in sorted(strata.items())},
        "by_meeting": [{"id": m["id"], "phase": m["step"], "scene": m["scene"],
                        "device_condition": m["device_condition"], "library_size": m["library_size"],
                        "attendance_checked": m["attendance_checked"], "confirmed_absent": m["absences"],
                        "effective_known_people": len(m["known_ids"]), "unknown_people": len(m["unknown_ids"]),
                        **({"person_trials": m["person_trials"]} if include_person_trials else {}),
                        "diarization": {k: _aggregate_diarization([v])["weighted"] for k, v in m["der"].items()},
                        "identity": {k: _identity_metrics(v) for k, v in m["identity"].items()}}
                       for m in meetings],
        "stratified_identity": _stratified_identity(meetings),
        "sampling_uncertainty": (_cluster_sensitivity(meetings) if cluster_bootstrap else
                                 {"status": "not_estimated", "option": "--cluster-bootstrap"}),
        "development_unseen_subset": None if seen_in_development is None else {
            "effective_known_person_meetings": sum(len(m["known_ids"] - seen_in_development) for m in meetings),
            "unknown_person_meetings": sum(len(m["unknown_ids"] - seen_in_development) for m in meetings)},
        "stage_screen": _stage_screen(records, meetings, evidence),
        "g0": {"result": "not_validated",
               "required_external_evidence": ["A31 exact model implementation parity",
                                               "A32 actual archive codec and independent query session receipts",
                                               "A33 calibrated dual-track and real Chinese speech",
                                               "independent authorized meeting sample sizes and engineering budget"]},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("annotations", type=Path, help="Local JSON of anonymous, authorized annotations only")
    parser.add_argument("--require-gate", choices=("G0", "G1", "G2", "G3", "G4"),
                        help="Fail closed unless a product gate is verified; scoring alone is not approval.")
    parser.add_argument("--cluster-bootstrap", action="store_true",
                        help="Estimate descriptive two-way meeting/person cluster sensitivity for pipeline metrics.")
    parser.add_argument("--person-trials", action="store_true",
                        help="Include local pseudonymous per-person durations, errors and stable latency in stdout.")
    parser.add_argument("--expected-commit", help="Require the annotations to name this exact candidate commit.")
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
        result = evaluate(json.loads(raw, object_pairs_hook=object_without_duplicate_fields),
                          include_person_trials=args.person_trials, cluster_bootstrap=args.cluster_bootstrap)
        if args.expected_commit is not None:
            if not result["declared_candidate"] or result["declared_candidate"]["commit"] != args.expected_commit:
                raise ValueError("expected candidate missing or mismatched; annotations are not evidence for this candidate")
        result["annotations_sha256"] = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, RecursionError) as exc:
        # Do not echo paths, pseudonyms, audio or arbitrary JSON in diagnostics.
        parser.error(str(exc) if type(exc) is ValueError else "could not read annotation manifest")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    if args.require_gate and result["stage_screen"][args.require_gate]["result"] != "passed":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
