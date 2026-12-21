"""Synthetic arithmetic checks only; these are not model or release evidence."""

import copy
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
