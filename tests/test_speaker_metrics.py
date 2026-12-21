"""Synthetic arithmetic checks only; these are not model or release evidence."""

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.evaluate_speaker_memory import evaluate


def span(start, end, speaker, *, source="microphone", epoch="one", **extras):
    return dict(source=source, epoch=epoch, start_ms=start, end_ms=end, speaker=speaker, **extras)


def display(anchor, predicted, *, shown=13_000, hidden=16_000, level="suggested", evidence=12_000):
    return dict(anchor=anchor, person=predicted, shown_ms=shown, hidden_ms=hidden,
                input_through_ms=evidence, level=level)


def fixture():
    return {
        "schema": 1,
        "evidence": "synthetic",
        "config": {"model": "fixture", "weights_sha256": "0" * 64, "preprocessing": "fixture-v1",
                   "policy": "fixture-frozen-v1"},
        "recordings": [
            dict(id="registration", family="source-one", digest="1"*64, step="enrollment", order=1, scene="single"),
            dict(id="calibration", family="source-two", digest="2"*64, step="development", order=2, scene="single"),
            dict(id="trial", family="source-three", digest="3"*64, step="blind", order=3, scene="single"),
        ],
        "enrollment": [{"person":"a", "meeting":"registration"}, {"person":"absent", "meeting":"registration"}],
        "runs": [{
            "meeting":"trial",
            "attendance":{"enrolled_present":["a"],"enrolled_absent":["absent"]},
            "clocks":[{"epoch":"one","source":"microphone","origin_ms":0,"duration_ms":32_000},
                      {"epoch":"one","source":"system","origin_ms":0,"duration_ms":32_000}],
            "reference":[span(0,4_000,"a"), span(8_000,12_000,"a"), span(19_000,23_000,"new")],
            "online":[span(0,4_000,"group3"), span(8_000,12_000,"group3"), span(19_000,23_000,"group1")],
            "offline":[span(0,4_000,"group9"), span(8_000,12_000,"group9"), span(19_000,23_000,"group7")],
            "manual":[], "pipeline":[],
        }],
    }


class SpeakerMetricsTests(unittest.TestCase):
    def test_anonymous_ids_may_permute_once_but_identity_is_never_relabelled(self):
        value = fixture()
        run = value["runs"][0]
        run["pipeline"] = [
            display(span(8_000,12_000,"group3"), "absent"),
            display(span(19_000,23_000,"group1"), "a", shown=23_000, hidden=26_000,
                    evidence=23_000, level="automatic"),
        ]
        got = evaluate(value)
        self.assertEqual(got["diarization"]["online"]["weighted"]["rate"], 0)
        self.assertEqual(got["diarization"]["offline"]["weighted"]["rate"], 0)
        scored = got["identity"]["pipeline"]
        self.assertEqual(scored["known_suggestion_recall"]["rate"], 0)
        self.assertEqual(scored["unknown_automatic_error"]["rate"], 1)
        self.assertEqual(scored["absent_name_exposures"], 1)
        self.assertEqual(got["g0"]["result"], "not_validated")

    def test_overlap_counts_two_person_seconds_and_background_echo_not_reference(self):
        value = fixture()
        run = value["runs"][0]
        run["reference"] = [
            span(0,10_000,"a"), span(5_000,10_000,"b"),
            span(5_000,10_000,"a", source="system", quality="echo"),
        ]
        run["online"] = [span(0,10_000,"g")]
        run["offline"] = [span(0,10_000,"g"), span(5_000,10_000,"h")]
        got = evaluate(value)
        score = got["diarization"]["online"]["weighted"]
        self.assertEqual(score["reference_ms"], 15_000)
        self.assertEqual(score["miss_ms"], 5_000)
        self.assertEqual(score["rate"], 1/3)
        self.assertEqual(got["diarization"]["online_nonoverlap"]["weighted"]["rate"], 0)
        self.assertEqual(got["diarization"]["offline"]["weighted"]["rate"], 0)

    def test_confusion_mapping_never_changes_mid_meeting(self):
        value = fixture()
        value["runs"][0]["reference"] = [span(0,5_000,"a"), span(5_000,10_000,"b")]
        value["runs"][0]["online"] = [span(0,10_000,"g")]
        self.assertEqual(evaluate(value)["diarization"]["online"]["weighted"]["confused_ms"], 5_000)

    def test_reject_all_and_no_reference_are_not_perfect_identity(self):
        got = evaluate(fixture())
        self.assertEqual(got["identity"]["pipeline"]["known_suggestion_recall"]["rate"], 0)
        self.assertIsNone(got["identity"]["pipeline"]["suggestion_precision"]["rate"])
        quiet = fixture()
        quiet["runs"][0].update(reference=[], online=[], offline=[])
        score = evaluate(quiet)["diarization"]["online"]["weighted"]
        self.assertIsNone(score["rate"])

    def test_refuses_duplicate_recording_lineage_byte_digest_and_no_future_evidence(self):
        for key in ("family","digest"):
            bad = fixture()
            bad["recordings"][2][key] = bad["recordings"][0][key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "leakage"):
                evaluate(bad)
        bad = fixture()
        bad["runs"][0]["pipeline"] = [display(span(8_000,12_000,"g"), "a", evidence=13_001)]
        with self.assertRaisesRegex(ValueError, "look-ahead"):
            evaluate(bad)

    def test_future_enrollment_cannot_leak_into_blind_identity(self):
        value = fixture()
        value["recordings"][0]["order"] = 4
        with self.assertRaisesRegex(ValueError, "strictly before"):
            evaluate(value)

    def test_stability_window_dual_deadline_and_unchanged_original(self):
        value = fixture()
        value["runs"][0]["manual"] = [display(span(8_000,12_000,"g"), "a")]
        value["runs"][0]["pipeline"] = [
            display(span(8_000,12_000,"g"), "a", shown=25_000, hidden=28_000, level="automatic"),
        ]
        old = copy.deepcopy(value)
        got = evaluate(value)
        self.assertEqual(got["identity"]["manual"]["stable_suggestion_on_time"]["rate"], 1)
        self.assertEqual(got["identity"]["pipeline"]["stable_automatic_on_time"]["rate"], 0)
        self.assertEqual(value, old)

    def test_count_per_person_once_across_episodes_and_manual_is_independent(self):
        value = fixture()
        value["runs"][0]["pipeline"] = [
            display(span(0,4_000,"g"), "a", shown=5_000, hidden=8_000, evidence=4_000),
            display(span(8_000,12_000,"g"), "a", shown=12_000, hidden=16_000),
        ]
        got = evaluate(value)
        self.assertEqual(got["identity"]["pipeline"]["suggestion_precision"]["denominator"], 1)
        self.assertEqual(got["identity"]["pipeline"]["suggestion_precision"]["numerator"], 1)
        self.assertEqual(got["identity"]["manual"]["known_suggestion_recall"]["rate"], 0)

    def test_quality_and_unknown_clock_bounds_cannot_be_ignored(self):
        multi = fixture()
        run = multi["runs"][0]
        run["reference"].append(span(9_000,10_000,"b"))
        run["pipeline"] = [display(span(8_000,12_000,"g"), "a", level="automatic")]
        self.assertEqual(evaluate(multi)["identity"]["pipeline"]["unsafe_auto_exposures"], 1)
        multi["runs"][0]["online"].append(span(20_000,50_000,"g"))
        with self.assertRaisesRegex(ValueError, "clock bounds"):
            evaluate(multi)

    def test_same_track_capture_epochs_cannot_double_count(self):
        value = fixture()
        value["runs"][0]["clocks"].append(
            {"epoch":"two","source":"microphone","origin_ms":20_000,"duration_ms":32_000})
        with self.assertRaisesRegex(ValueError, "overlapping clock bounds"):
            evaluate(value)

    def test_hand_scored_durations_refusals_and_wrong_revisions(self):
        v = fixture()
        r = v["runs"][0]
        v["enrollment"].append(dict(person="b", meeting="registration"))
        r["attendance"]["enrolled_present"].append("b")
        r["reference"] = [span(0,4000,"a"), span(6000,10000,"a"),
                          span(11000,15000,"b"), span(17000,21000,"b"),
                          span(22000,26000,"u"), span(27000,31000,"u")]
        def auto(start, end, predicted, shown):
            return display(span(start, end, "g"), predicted, shown=shown, hidden=shown+1200,
                           evidence=end, level="automatic")
        r["pipeline"] = [
            auto(0,4000,"a",4000), auto(0,4000,"a",5400),
            auto(6000,9000,"absent",10000), auto(6000,9000,"a",11300),
            auto(22000,24000,"b",24000)]
        got = evaluate(v, include_person_trials=True)
        s = got["identity"]["pipeline"]
        self.assertEqual(s["automatic_precision_person_ms"],
                         {"numerator":4000,"denominator":9000,"rate":4/9})
        self.assertEqual(s["known_wrong_automatic"]["rate"], .5)
        self.assertEqual(s["known_rejected_automatic"]["rate"], .5)
        self.assertEqual(s["unknown_auto_wrong_ms"], 2000)
        self.assertEqual(s["comparable_unknown_automatic_error"]["rate"], 1)
        self.assertEqual(s["wrong_name_visible_person_ms"], 2400)
        self.assertEqual(s["mean_known_clear_coverage"]["rate"], .25)
        self.assertEqual(s["auto_uncovered_clear_ms"], 15000)
        self.assertEqual(s["absent_auto_person_meetings"], 1)
        self.assertEqual(len(got["by_meeting"][0]["person_trials"]["pipeline"]), 3)
        self.assertNotIn("person_trials", evaluate(v)["by_meeting"][0])

    def test_one_natural_turn_split_by_overlap_is_not_two_independent_turns(self):
        v = fixture()
        v["runs"][0]["reference"] = [span(0,12000,"a"), span(5000,6000,"u")]
        s = evaluate(v)["identity"]["pipeline"]
        self.assertEqual(s["known_suggestion_recall"]["denominator"], 0)
        self.assertEqual(s["short_known"], 1)
        self.assertEqual(s["comparable_unknown_automatic_error"]["denominator"], 0)

    def test_partial_or_wrong_source_unresolved_and_silent_have_no_free_accuracy(self):
        v = fixture()
        r = v["runs"][0]
        r["reference"] += [span(9000,10000,"u"), span(20500,21000,"x",quality="unscored")]
        r["pipeline"] = [
            display(span(8000,12000,"g"), "a", level="automatic"),
            display(span(16000,17000,"g"), "a", level="automatic", shown=18000, hidden=21000, evidence=17000),
            display(span(20000,22000,"g"), "a", level="automatic", shown=23000, hidden=26000, evidence=22000)]
        s = evaluate(v)
        ns = s["identity"]["pipeline"]
        self.assertEqual(ns["automatic_precision_person_ms"]["rate"], 0)
        self.assertEqual(ns["auto_unresolved_ms"], 7000)
        self.assertEqual(ns["unsafe_auto_by_reason"]["mixed_or_overlapping"], 1)
        self.assertEqual(ns["unsafe_auto_by_reason"]["no_reference_speech"], 1)
        self.assertEqual(ns["unsafe_auto_by_reason"]["unresolved"], 1)
        self.assertEqual(s["diarization"]["online"]["weighted"]["unresolved_annotation_track_ms"], 500)

    def test_timing_uses_own_turn_and_both_realtime_clocks(self):
        v = fixture()
        r = v["runs"][0]
        r["reference"] = [span(0,20000,"a"), span(24000,28000,"a")]
        # 20 s of eligible voice, then silence: not >20 s merely because 22
        # wall-seconds have elapsed. Human backfill cannot rescue a late name.
        r["pipeline"] = [display(span(0,4000,"g"), "a", shown=22000, hidden=25000, evidence=4000)]
        self.assertEqual(evaluate(v)["identity"]["pipeline"]["stable_suggestion_on_time"]["numerator"], 1)
        r["pipeline"] = [display(span(0,4000,"g"), "a", shown=27000, hidden=28000, evidence=4000)]
        self.assertEqual(evaluate(v)["identity"]["pipeline"]["stable_suggestion_on_time"]["numerator"], 0)
        # A short exposure for the first turn ending just when the second turn
        # ends is not a stable suggestion from that first turn.
        r["reference"] = [span(0,4000,"a"), span(8000,12000,"a")]
        r["pipeline"] = [display(span(0,4000,"g"), "a", shown=11900, hidden=12000, evidence=4000)]
        self.assertEqual(evaluate(v)["identity"]["pipeline"]["stable_suggestion_on_time"]["numerator"], 0)
        r["pipeline"][0]["anchor"] = span(8000,10000,"g")
        r["pipeline"][0]["input_through_ms"] = 10000
        self.assertEqual(evaluate(v)["identity"]["pipeline"]["stable_suggestion_on_time"]["numerator"], 1)

    def test_declared_holdouts_may_not_be_omitted_or_retuned_and_phase_is_locked(self):
        v = fixture()
        v["runs"].clear()
        with self.assertRaisesRegex(ValueError, "all declared"):
            evaluate(v)
        v = fixture()
        v["recordings"][1]["order"] = 7
        with self.assertRaisesRegex(ValueError, "development"):
            evaluate(v)
        v = fixture()
        r = display(span(8_000,12_000,"g"), "a")
        r["phase"] = "human-corrected"
        v["runs"][0]["pipeline"] = [r]
        with self.assertRaisesRegex(ValueError, "human corrections"):
            evaluate(v)
        v = fixture()
        v["recordings"][2]["scene"] = "system"
        with self.assertRaisesRegex(ValueError, "contradicts"):
            evaluate(v)

    def test_count_by_scene_field_unseen_people_and_empty_denominators(self):
        v = fixture()
        v["recordings"][1]["development_people"] = ["a"]
        v["recordings"][2]["device_condition"] = "changed"
        v["runs"][0]["reference"].extend([span(26_000,30_000,"new")])
        field = copy.deepcopy(v["runs"][0])
        field["meeting"] = "field"
        # No humans or credits for this quiet field run. Its unsafe event is
        # still a hard zero-error violation, even though there is no denominator.
        field.update(online=[], offline=[], reference=[], manual=[],
                     pipeline=[display(span(0,4000,"g"), "a", level="automatic")])
        v["runs"].append(field)
        v["recordings"].append(dict(id="field", family="source-four", digest="4"*64,
                                    step="live", order=4, scene="single"))
        got = evaluate(v)
        self.assertEqual(got["development_unseen_subset"],
                         {"effective_known_person_meetings":0, "unknown_person_meetings":1})
        self.assertEqual(got["identity"]["pipeline"]["comparable_unknown_automatic_error"]["denominator"], 1)
        checks = got["stage_screen"]["G3"]["scenes"]["single"]["checks"]
        get = lambda name, scope=None: next(c for c in checks if c["criterion"] == name and c.get("scope") == scope)
        self.assertEqual(get("independent_meetings")["actual"], 1)
        self.assertEqual(get("field_meetings")["actual"], 0)
        self.assertEqual(get("field_unknown")["actual"], 0)
        self.assertEqual(get("unattributable_automatic_exposures","live")["status"], "failed")
        self.assertEqual(get("automatic_precision_person","live")["status"], "insufficient")
        self.assertEqual(got["stratified_identity"]["device:changed"]["meetings"], 1)
        for stage in ("G0","G1","G2","G3","G4"):
            self.assertNotEqual(got["stage_screen"][stage]["result"], "passed")

    def test_true_dual_overlap_vs_replayed_echo(self):
        v = fixture()
        v["recordings"][2]["scene"] = "dual"
        run = v["runs"][0]
        run["reference"] = [span(0,4000,"a"), span(0,4000,"b",source="system"),
                            span(8000,12000,"a"), span(8000,12000,"a",source="system",quality="echo")]
        run["online"] = [span(0,4000,"ga"), span(0,4000,"gb",source="system"), span(8000,12000,"ga")]
        got = evaluate(v)
        self.assertEqual(got["diarization"]["online"]["weighted"]["reference_ms"], 12000)
        self.assertEqual(got["diarization"]["online_nonoverlap"]["weighted"]["reference_ms"], 4000)
        self.assertEqual(got["stratified_identity"]["overlap:True"]["meetings"], 1)
        both = dict(run["reference"][0], source="system")
        run["reference"][1] = dict(both, quality="gap")
        self.assertEqual(evaluate(v)["diarization"]["online"]["weighted"]["capture_gap_track_ms"], 4000)

    def test_actual_cli_reports_digest_and_fails_closed_for_every_gate(self):
        target = Path(__file__).resolve().parents[1] / "tools/evaluate_speaker_memory.py"
        v = fixture()
        v["evidence"] = "authorized-human-annotations"  # Caller declaration is NOT an attestation.
        v["candidate"] = {"commit":"a"*40, "version":"0.3.0", "build":81}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "synthetic.json"
            path.write_text(json.dumps(v))
            def invoke(*args):
                return subprocess.run([sys.executable, str(target), str(path), *args], capture_output=True, text=True)
            normal = invoke("--expected-commit", "a"*40)
            self.assertEqual(normal.returncode, 0)
            report = json.loads(normal.stdout)
            self.assertEqual(report["annotations_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(report["declared_candidate"], v["candidate"])
            self.assertEqual(invoke("--expected-commit", "b"*40).returncode, 2)
            for stage in ("G0","G1","G2","G3","G4"):
                with self.subTest(stage=stage):
                    self.assertEqual(invoke("--require-gate", stage).returncode, 3)
            # An experiment cannot import a caller-declared proof key or a
            # positive approval boolean and turn itself into a release authority.
            v["approved"] = True
            path.write_text(json.dumps(v))
            self.assertEqual(invoke("--require-gate","G3").returncode, 2)

    def test_valid_anchor_and_later_ambiguous_revision_do_not_double_source_duration(self):
        v = fixture()
        r = v["runs"][0]
        r["reference"] = [span(0,4000,"a"), span(4000,6000,"new"), span(8000,12000,"a")]
        r["pipeline"] = [
            display(span(0,4000,"g"), "a", shown=6000, hidden=9000, evidence=4000, level="automatic"),
            display(span(2000,6000,"g"), "a", shown=10000, hidden=13000, evidence=6000, level="automatic")]
        s = evaluate(v)["identity"]["pipeline"]
        self.assertEqual(s["auto_unresolved_ms"], 4000)
        self.assertEqual(s["auto_correct_ms"], 2000)
        self.assertEqual(s["automatic_precision_person_ms"]["denominator"], 6000)

    def test_all_g3_numeric_checks_pass_in_one_simulated_scene_and_no_gate_opens(self):
        v = fixture()
        v["recordings"] = v["recordings"][:2]
        v["runs"] = []
        known_ids = [f"actor{i}" for i in range(16)]
        v["enrollment"] = [dict(person=a, meeting="registration") for a in known_ids]
        for i in range(30):
            field = i % 3 == 0
            if i in {0,1,2,4,5}:
                known, new = [], [f"u{5*i+n}" for n in range(5)]
            else:
                known = [known_ids[(4*i+n)%len(known_ids)] for n in range(4)]
                new = [f"v{2*i+n}" for n in range(2)]
            identity = f"q{i}"
            v["recordings"].append(dict(id=identity, family=identity, digest=hashlib.sha256(identity.encode()).hexdigest(),
                                        step="live" if field else "blind", order=3+i, scene="single",
                                        device_condition="changed" if i<5 else "baseline"))
            r = dict(meeting=identity, clocks=[{"epoch":"one","source":"microphone",
                                                "origin_ms":0,"duration_ms":120000}],
                     reference=[], online=[], offline=[], manual=[], pipeline=[],
                     attendance={"enrolled_present":known, "enrolled_absent":sorted(set(known_ids)-set(known))})
            for n, person in enumerate(known + new):
                start = n*12000
                for lo, hi in ((start,start+4000),(start+5000,start+9000)):
                    r["reference"].append(span(lo,hi,person))
                    r["online"].append(span(lo,hi,f"g{n}"))
                    r["offline"].append(span(lo,hi,f"h{n}"))
                    if person in known:
                        r["pipeline"].append(display(span(lo,hi,f"g{n}"), person,
                                                     shown=hi, hidden=hi+3000, evidence=hi, level="automatic"))
            v["runs"].append(r)
        g3 = evaluate(v)["stage_screen"]["G3"]
        self.assertEqual([x for x in g3["scenes"]["single"]["checks"] if x["status"]!="passed"], [])
        self.assertEqual(g3["scenes"]["single"]["result"], "insufficient")
        self.assertEqual(g3["result"], "insufficient")
        self.assertTrue(any(x["status"]=="insufficient" for x in g3["scenes"]["dual"]["checks"]))

    def test_silent_attendee_is_not_absent_and_undeclared_roster_is_insufficient(self):
        v = fixture()
        r = v["runs"][0]
        r["attendance"] = {"enrolled_present":["a", "absent"],"enrolled_absent":[]}
        r["pipeline"] = [display(span(8000,12000,"g"),"absent", level="automatic")]
        scored = evaluate(v)["identity"]["pipeline"]
        self.assertEqual(scored["absent_auto_exposures"], 0)
        self.assertEqual(scored["names_with_no_reference_speech_events"], 1)
        del r["attendance"]
        got = evaluate(v)
        self.assertIsNone(got["identity"]["pipeline"]["absent_auto_exposures"])
        self.assertEqual(got["identity"]["pipeline"]["attendance_roster_coverage"]["rate"], 0)
        r["attendance"] = {"enrolled_present":[],"enrolled_absent":["a","absent"]}
        with self.assertRaisesRegex(ValueError, "attendance"):
            evaluate(v)

    def test_cluster_remains_descriptive_and_zero_unknown_errors_are_not_population_bound(self):
        v = fixture()
        first = v["runs"][0]
        first["pipeline"] = [display(span(8000,12000,"g"),"a",level="automatic")]
        second = copy.deepcopy(first)
        second["meeting"] = "next"
        v["enrollment"].append(dict(person="b", meeting="registration"))
        first["attendance"]["enrolled_absent"].append("b")
        second["attendance"] = {"enrolled_present":["b"],"enrolled_absent":["a","absent"]}
        second["reference"] = [span(0,4000,"b"), span(8000,12000,"b"), span(20000,25000,"u2")]
        second["pipeline"] = []
        v["runs"].append(second)
        v["recordings"].append(dict(id="next", family="fresh", digest="4"*64, step="live", order=4, scene="single"))
        g = evaluate(v, cluster_bootstrap=True)
        estimates = g["sampling_uncertainty"]["metrics"]
        self.assertEqual(estimates["known_automatic_recall"]["status"], "descriptive_only")
        self.assertEqual(estimates["unknown_automatic_error"]["status"], "no_observed_variation_not_a_population_bound")
        self.assertNotIn("person_trials", g["by_meeting"][0])
        self.assertEqual(g["sampling_uncertainty"], evaluate(v, cluster_bootstrap=True)["sampling_uncertainty"])

    def test_nonoverlap_der_cannot_remap_speakers_to_hide_switches(self):
        v = fixture()
        r = v["runs"][0]
        r["reference"] = [span(0,1000,"a"), span(1000,2000,"b"),
                          span(3000,13000,"a"), span(3000,13000,"c"),
                          span(14000,24000,"b"), span(14000,24000,"c")]
        r["online"] = [span(0,1000,"gb"), span(1000,2000,"ga"),
                       span(3000,13000,"ga"), span(3000,13000,"gc"),
                       span(14000,24000,"gb"), span(14000,24000,"gc")]
        got = evaluate(v)["diarization"]
        self.assertEqual(got["online"]["weighted"]["confused_ms"], 2000)
        self.assertEqual(got["online_nonoverlap"]["weighted"]["rate"], 1)
