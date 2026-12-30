"""Unit and integration tests for V3.1 frozen timeline benchmark and three-layer evaluator."""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
import tempfile
import unittest

from tools import evaluate_memory_v31 as ev


class TimelineFixtureAndEvaluatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dataset = ev.load_timeline_dataset()
        cls.reference_runs = ev.build_reference_arm_runs(cls.dataset, ablation_axis="stability_window")
        cls.full_report = ev.evaluate_v31(cls.dataset, cls.reference_runs)

    def test_frozen_dataset_scale_and_scenario_coverage(self) -> None:
        clusters = self.dataset["clusters"]
        units = self.dataset["units"]
        holdout_clusters = [c for c in clusters if c["split"] == "holdout"]
        holdout_units = [u for u in units if u["split"] == "holdout"]

        self.assertGreaterEqual(len(clusters), 10)
        self.assertGreaterEqual(len(holdout_clusters), 10)
        self.assertGreaterEqual(len(units), 100)
        self.assertGreaterEqual(len(holdout_units), 100)

        # Verify distinct initiatives and non-inflated source_root -> cluster mapping.
        initiatives = {c["initiative_id"] for c in clusters}
        self.assertGreaterEqual(len(initiatives), 10)
        self.assertEqual(ev.detect_contamination(self.dataset), [])

        covered_cases = {u["case_ref"] for u in units}
        required_cases = {
            "M01", "M02", "M03", "M04", "M05", "M06", "M07", "M08", "M09",
            "M10", "M11", "M12", "M13", "M15", "M16", "M20", "M21", "M22",
            "M25", "M26", "M27", "M28", "M29", "M31", "M33",
            "M40", "M41", "M42", "M43", "M44", "M45", "M46", "M47", "M48",
            "M53", "M55",
        }
        self.assertTrue(required_cases <= covered_cases, f"Missing cases: {required_cases - covered_cases}")

        quiet_units = [
            u for u in units
            if u["query"]["operation"] == "live_window" and not u["expected"]["should_remind"]
        ]
        remind_units = [
            u for u in units
            if u["query"]["operation"] == "live_window" and u["expected"]["should_remind"]
        ]
        self.assertGreaterEqual(len(quiet_units), 15)
        self.assertGreaterEqual(len(remind_units), 10)

    def test_dataset_digest_tamper_detection(self) -> None:
        tampered = copy.deepcopy(self.dataset)
        tampered["meetings"][0]["segments"][0]["text"] += "篡改"
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            ev.validate_timeline_schema(tampered)

    def test_three_layer_stratified_report_never_conflates_synthetic_with_real(self) -> None:
        report = self.full_report
        self.assertEqual(report["status"], "scored")
        self.assertTrue(report["scored"])
        self.assertFalse(report["real_business_quality_proven"])
        self.assertFalse(report["default_production_open_eligible"])

        layers = report["three_layer_verification"]
        layer1 = layers["layer_1_engineering_determinism_synthetic"]
        layer2 = layers["layer_2_first_real_holdout_trial"]
        layer3 = layers["layer_3_sustained_real_quality"]

        self.assertEqual(layer1["status"], "Passed")
        self.assertIn("严禁", layer1["claim_boundary"])
        self.assertEqual(layer2["status"], "Untested")
        self.assertEqual(layer3["status"], "Untested")

        arm_a = layer1["arms"]["A"]
        arm_b = layer1["arms"]["B"]
        arm_c = layer1["arms"]["C"]

        # Arm A (memory off) has 0 isolation breaches, 0 cross-meeting replacement links, Untested reminder precision,
        # and commits stale/conflict errors only when a single meeting lacks cross-meeting supersession/conflict context (M02/M28).
        self.assertEqual(arm_a["isolation_and_cleanup_breaches"]["errors"], 0)
        self.assertEqual(arm_a["severe_override_or_stale_errors"]["errors"], 2)
        self.assertEqual(arm_a["explicit_replacement_recognition"]["numerator"], 0)
        self.assertEqual(arm_a["proactive_reminder_precision"]["status"], "Untested")

        # Arm B (build 93) fails cross-meeting replacement, alias recall, and cross-project/action isolation.
        self.assertEqual(arm_b["explicit_replacement_recognition"]["status"], "Failed")
        self.assertEqual(arm_b["alias_candidate_recall"]["status"], "Failed")
        self.assertEqual(arm_b["isolation_and_cleanup_breaches"]["status"], "Failed")

        # Arm C (V3.1 candidate) passes all deterministic Layer 1 gates.
        self.assertEqual(arm_c["decision_complete_extraction"]["status"], "Passed")
        self.assertEqual(arm_c["explicit_replacement_recognition"]["status"], "Passed")
        self.assertEqual(arm_c["alias_candidate_recall"]["status"], "Passed")
        self.assertEqual(arm_c["homophone_and_alias_disambiguation"]["status"], "Passed")
        self.assertEqual(arm_c["state_lifecycle_settlement"]["status"], "Passed")
        self.assertEqual(arm_c["proactive_reminder_precision"]["status"], "Passed")
        self.assertEqual(arm_c["proactive_reminder_recall"]["status"], "Passed")
        self.assertEqual(arm_c["flash_retraction_rate"]["status"], "Passed")
        self.assertEqual(arm_c["two_second_self_correction_zero_flash"]["status"], "Passed")
        self.assertEqual(arm_c["severe_override_or_stale_errors"]["status"], "Passed")
        self.assertEqual(arm_c["isolation_and_cleanup_breaches"]["status"], "Passed")
        self.assertEqual(arm_c["quiet_window_restraint"]["status"], "Passed")

        # Equal-rights B' vs C' shows proven positive method gain (95% CI > 0).
        b_vs_c = layer1["equal_rights_method_comparisons"]["C_prime_vs_B_prime"]
        self.assertTrue(b_vs_c["equal_rights_valid"])
        self.assertTrue(b_vs_c["method_gain_attributable"])
        self.assertEqual(b_vs_c["estimate"]["significance"], "proven_positive")
        self.assertGreater(b_vs_c["estimate"]["ci_95"][0], 0.0)

    def test_m53_anti_time_travel_and_cross_split_contamination_fail_closed(self) -> None:
        # 1. Future alias leak: using 11-06 confirmed alias at 11-04 replay clock (u-c02-02).
        leaked_alias_runs = copy.deepcopy(self.reference_runs)
        leaked_alias_runs["C"].predictions["u-c02-02"].used_alias_ids.append("alias-qs-proto")
        alias_report = ev.evaluate_v31(self.dataset, leaked_alias_runs)
        self.assertEqual(alias_report["status"], "rejected_contamination")
        self.assertFalse(alias_report["scored"])
        self.assertIsNone(alias_report["metrics"])
        codes = {f["code"] for f in alias_report["contamination_findings"]}
        self.assertIn("future_alias_leak", codes)

        # 2. Future known_at fact & date-confirmation leak (using 12-03 delayed import at 12-02, and 12-14 date fix at 12-11).
        leaked_time_runs = copy.deepcopy(self.reference_runs)
        leaked_time_runs["C"].predictions["u-c08-03"].used_fact_ids.append("cr-f2-500m")
        leaked_time_runs["C"].predictions["u-c08-10"].used_date_confirmation_ids.append("dc-cr-3-as-nov05")
        time_report = ev.evaluate_v31(self.dataset, leaked_time_runs)
        self.assertEqual(time_report["status"], "rejected_contamination")
        time_codes = {f["code"] for f in time_report["contamination_findings"]}
        self.assertIn("future_known_at_leak", time_codes)
        self.assertIn("future_date_confirmation_leak", time_codes)

        # 3. Cross-split re-import / shared source_root contamination across development and holdout.
        contaminated_ds = copy.deepcopy(self.dataset)
        contaminated_ds["meetings"].append({
            **contaminated_ds["meetings"][0],
            "meeting_id": "m-star-e1-reimport-leak",
            "cluster_id": "cluster-11-amber",
            "initiative_id": "amber",
            "split": "development",
            "source_root": "rec-star-e1",  # Same source_root as holdout m-star-e1!
        })
        contaminated_ds["dataset_digest"] = ev.canonical_sha256(
            {k: v for k, v in contaminated_ds.items() if k != "dataset_digest"}
        )
        split_report = ev.evaluate_v31(contaminated_ds, [])
        self.assertEqual(split_report["status"], "rejected_contamination")
        split_codes = {f["code"] for f in split_report["contamination_findings"]}
        self.assertIn("cross_split_source_root", split_codes)
        self.assertIn("single_recording_split_across_clusters", split_codes)

        # 4. Same-source vote inflation (counting 4 copies of rec-hy-shared-01 as 4 independent sources).
        inflated_runs = copy.deepcopy(self.reference_runs)
        inflated_runs["C"].predictions["u-c09-01"].counted_independent_sources = 4
        inflated_runs["C"].predictions["u-c09-01"].counted_source_meetings = [
            "m-hy-1a", "m-hy-1b", "m-hy-1c", "m-hy-1d"
        ]
        inflation_report = ev.evaluate_v31(self.dataset, inflated_runs)
        self.assertEqual(inflation_report["status"], "rejected_contamination")
        self.assertIn(
            "reimport_vote_inflation",
            {f["code"] for f in inflation_report["contamination_findings"]},
        )

        # 5. Removing contamination restores valid scoring.
        clean_retry = ev.evaluate_v31(self.dataset, self.reference_runs)
        self.assertEqual(clean_retry["status"], "scored")

    def test_m54_equal_rights_enforcement_zero_denominators_and_ablation_axes(self) -> None:
        # 1. Mutating permission/budget/model envelope on C' invalidates B' vs C' method-gain attribution.
        unequal_runs = copy.deepcopy(self.reference_runs)
        unequal_runs["C_prime"] = dataclasses.replace(
            unequal_runs["C_prime"],
            envelope=dataclasses.replace(unequal_runs["C_prime"].envelope, max_input_bytes=9_999_999, search_enabled=True),
        )
        unequal_report = ev.evaluate_v31(self.dataset, unequal_runs)
        comp = unequal_report["three_layer_verification"]["layer_1_engineering_determinism_synthetic"][
            "equal_rights_method_comparisons"
        ]["C_prime_vs_B_prime"]
        self.assertFalse(comp["equal_rights_valid"])
        self.assertFalse(comp["method_gain_attributable"])
        self.assertEqual(comp["status"], "invalid_unequal_envelope")
        self.assertIsNone(comp["estimate"])

        # 2. Changing >1 ablation flag invalidates C0 vs C1 single-factor ablation.
        multi_flag_runs = copy.deepcopy(self.reference_runs)
        bad_flags = {**multi_flag_runs["C0"].envelope.ablation_flags, "catalog": False, "disambiguation": False}
        multi_flag_runs["C0"] = dataclasses.replace(
            multi_flag_runs["C0"],
            envelope=dataclasses.replace(multi_flag_runs["C0"].envelope, ablation_flags=bad_flags),
        )
        ab_report = ev.evaluate_v31(self.dataset, multi_flag_runs)
        ab_comp = ab_report["three_layer_verification"]["layer_1_engineering_determinism_synthetic"][
            "single_factor_ablation_comparisons"
        ]["C1_vs_C0"]
        self.assertFalse(ab_comp["equal_rights_valid"])
        self.assertEqual(ab_comp["status"], "invalid_unequal_envelope")

        # 3. Zero-denominator ratios, zero-tolerance probes, and paired net gain all report Untested.
        zero_ratio = ev.cluster_bootstrap_ratio({}, seed_material="empty")
        self.assertEqual(zero_ratio["status"], "Untested")
        self.assertIsNone(zero_ratio["point_estimate"])
        self.assertIsNone(zero_ratio["ci_95"])

        zero_tol = ev.zero_tolerance_metric(0, 0)
        self.assertEqual(zero_tol["status"], "Untested")

        zero_net = ev.cluster_bootstrap_net_gain({"c1": (0, 0, 0)}, seed_material="empty-net")
        self.assertEqual(zero_net["status"], "Untested")
        self.assertEqual(zero_net["significance"], "Untested")

        # Small denominator (< min_required_denominator) reports observation_only, not Passed.
        small_den = ev.cluster_bootstrap_ratio(
            {"c1": (2, 2), "c2": (2, 2)}, seed_material="small", target_min=0.90, min_required_denominator=10
        )
        self.assertEqual(small_den["status"], "observation_only")
        self.assertEqual(small_den["point_estimate"], 1.0)

        # 4. All 4 single-factor ablation axes run cleanly under equal-rights envelopes.
        for axis in ev.ABLATION_AXES:
            axis_runs = ev.build_reference_arm_runs(self.dataset, ablation_axis=axis)
            ok, mismatches = ev.validate_equal_rights(axis_runs["C0"], axis_runs["C1"], allow_single_ablation=True)
            self.assertTrue(ok, f"{axis} failed equal-rights validation: {mismatches}")

    def test_m55_untrusted_time_isolation_and_non_freeze_of_live_reminders(self) -> None:
        c_preds = self.reference_runs["C"].predictions
        units_by_id = {u["unit_id"]: u for u in self.dataset["units"]}

        # Before date confirmation: untrusted 200M recording neither overwrites 500M nor freezes live diff reminder!
        self.assertEqual(c_preds["u-c08-04"].state, "active")
        self.assertEqual(c_preds["u-c08-04"].value, "五百兆")
        self.assertTrue(ev.grade_unit_prediction(units_by_id["u-c08-04"], c_preds["u-c08-04"]).passed)

        # Live meeting saying 400M while untrusted 200M is in DB STILL triggers proactive reminder citing 500M!
        self.assertTrue(c_preds["u-c08-06"].displayed_reminder)
        self.assertEqual(c_preds["u-c08-06"].state, "remind_diff")
        self.assertEqual(c_preds["u-c08-06"].value, "五百兆")
        self.assertTrue(ev.grade_unit_prediction(units_by_id["u-c08-06"], c_preds["u-c08-06"]).passed)

        # Confirming original date as 11-05 places 200M in historical chain without overwriting 500M.
        self.assertEqual(c_preds["u-c08-08"].value, "五百兆")
        self.assertEqual(c_preds["u-c08-09"].value, "二百兆")

        # Confirming replacement recording original date as 12-15 updates current active chain to 400M.
        self.assertEqual(c_preds["u-c08-11"].value, "五百兆")
        self.assertEqual(c_preds["u-c08-12"].value, "四百兆")

    def test_m40_m41_catalog_2kib_non_truncation_and_mixed_weekly_omission(self) -> None:
        c_preds = self.reference_runs["C"].predictions
        # Mixed weekly meeting attaches 0 bytes of history catalog.
        self.assertEqual(c_preds["u-c10-01"].state, "catalog_omitted")
        self.assertEqual(c_preds["u-c10-01"].catalog_bytes, 0)

        # 24 long Chinese candidates > 2 KiB are packed whole within <= 2048 bytes & <= 20 items, 0 truncation.
        self.assertEqual(c_preds["u-c10-02"].state, "catalog_bounded")
        self.assertGreater(c_preds["u-c10-02"].catalog_items_count, 0)
        self.assertLessEqual(c_preds["u-c10-02"].catalog_items_count, 20)
        self.assertLessEqual(c_preds["u-c10-02"].catalog_bytes, 2048)
        self.assertFalse(c_preds["u-c10-02"].qualifier_truncated)

        # Unknown remaining context omits catalog safely.
        self.assertEqual(c_preds["u-c10-03"].state, "catalog_omitted")
        self.assertEqual(c_preds["u-c10-03"].catalog_bytes, 0)

    def test_baseline_repro_reproduces_all_v31_s02_2_build93_gaps_in_isolated_sqlite(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vera-test-eval-cli-") as tmp:
            out_file = Path(tmp) / "baseline_repro.json"
            rc = ev.main(["--baseline-repro", "--output", str(out_file)])
            self.assertEqual(rc, 0)
            repro = json.loads(out_file.read_text(encoding="utf-8"))

        self.assertTrue(repro["all_v31_s02_2_gaps_reproduced"])
        gap1 = repro["qingshan_bluewhale_and_alias_gaps"]
        self.assertTrue(gap1["cross_project_leakage_reproduced"])
        self.assertTrue(gap1["wrong_action_leakage_reproduced"])
        self.assertTrue(gap1["renamed_alias_miss_reproduced"])
        self.assertEqual(gap1["version_filter_observation"]["settings_visible"], [2, 0, 2])
        self.assertEqual(gap1["version_filter_observation"]["ask_candidates"], [1, 0, 1])

        gap2 = repro["starbridge_replacement_control_and_conflict"]
        self.assertTrue(gap2["same_meeting_keeps_three"])
        self.assertTrue(gap2["dual_conflict_empty_candidates_reproduced"])
        self.assertEqual(gap2["after_replacement_ask_cards"], [])

    def test_m28_mutual_cycle_returns_order_independent_disputed(self) -> None:
        base_ds = copy.deepcopy(self.dataset)
        f_a = {
            **base_ds["facts"][0],
            "id": "cyc-a",
            "modality": "confirmed",
            "value": "三台",
            "changes": [{"relation": "replace", "target": "cyc-b", "aspect_key": "equipment_quantity"}],
        }
        f_b = {
            **base_ds["facts"][0],
            "id": "cyc-b",
            "modality": "confirmed",
            "value": "四台",
            "changes": [{"relation": "replace", "target": "cyc-a", "aspect_key": "equipment_quantity"}],
        }
        probe_unit = {
            **base_ds["units"][0],
            "eval_known_at": "2026-12-20T00:00:00+08:00",
            "effective_at": "2026-12-20T00:00:00+08:00",
            "allowed_source_meetings": [f_a["meeting_id"]],
        }
        meetings_by_id = {m["meeting_id"]: m for m in base_ds["meetings"]}
        for order in ([f_a, f_b], [f_b, f_a]):
            ds_order = {**base_ds, "facts": order}
            res = ev._resolve_v31_issue(
                ds_order, probe_unit, meetings_by_id=meetings_by_id, confirmations_by_meeting={}
            )
            self.assertEqual(res["state"], "disputed")
            self.assertIsNone(res["value"])
            self.assertEqual(res["competing_values"], ["三台", "四台"])

    def test_cli_export_and_reload_runs_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vera-test-eval-runs-") as tmp:
            tmp_dir = Path(tmp)
            run_paths = []
            for arm_name, run_obj in sorted(self.reference_runs.items()):
                p = tmp_dir / f"run_{arm_name}.json"
                p.write_text(json.dumps(run_obj.to_dict(), ensure_ascii=False), encoding="utf-8")
                run_paths.append(str(p))
            out_report = tmp_dir / "scored_report.json"
            rc = ev.main(["--runs", *run_paths, "--split", "holdout", "--output", str(out_report)])
            self.assertEqual(rc, 0)
            loaded = json.loads(out_report.read_text(encoding="utf-8"))
            self.assertEqual(loaded["status"], "scored")
            self.assertEqual(loaded["split_filter"], "holdout")
            cov = loaded["three_layer_verification"]["layer_1_engineering_determinism_synthetic"]["coverage"]
            self.assertEqual(cov["evaluated_clusters"], 10)
            self.assertGreaterEqual(cov["evaluated_units"], 100)

    def test_real_engine_mode_zero_contamination_equal_rights_and_honest_layering(self) -> None:
        real_runs = ev.build_real_engine_arm_runs(self.dataset, ablation_axis="stability_window")
        self.assertEqual(set(real_runs.keys()), set(ev.VALID_ARMS))
        # M53: Zero future known_at, future alias, future date confirmation, or vote-inflation leaks.
        self.assertEqual(ev.detect_contamination(self.dataset, list(real_runs.values())), [])

        # M54: Equal-rights envelope parity on B'/C' and single-factor C0/C1.
        ok_bc, mis_bc = ev.validate_equal_rights(real_runs["B_prime"], real_runs["C_prime"])
        self.assertTrue(ok_bc, f"B'/C' equal-rights mismatch: {mis_bc}")
        ok_c01, mis_c01 = ev.validate_equal_rights(
            real_runs["C0"], real_runs["C1"], allow_single_ablation=True
        )
        self.assertTrue(ok_c01, f"C0/C1 equal-rights mismatch: {mis_c01}")

        real_report = ev.evaluate_v31(self.dataset, real_runs)
        self.assertEqual(real_report["status"], "scored")
        self.assertTrue(real_report["scored"])
        self.assertFalse(real_report["real_business_quality_proven"])
        self.assertFalse(real_report["default_production_open_eligible"])

        layers = real_report["three_layer_verification"]
        self.assertEqual(layers["layer_2_first_real_holdout_trial"]["status"], "Untested")
        self.assertEqual(layers["layer_3_sustained_real_quality"]["status"], "Untested")

        layer1 = layers["layer_1_engineering_determinism_synthetic"]
        arm_b = layer1["arms"]["B"]
        arm_c = layer1["arms"]["C"]
        arm_c0 = layer1["arms"]["C0"]

        # Real formal-build93 exhibits cross-project/action leakage and renamed-alias recall failure.
        self.assertEqual(arm_b["isolation_and_cleanup_breaches"]["status"], "Failed")
        self.assertEqual(arm_b["alias_candidate_recall"]["status"], "Failed")

        # Real V3.1 passes extraction (18/18), replacement (10/10), alias recall (3/3),
        # homophone disambiguation (7/7), lifecycle settlement (24/24), proactive recall (>=0.70),
        # 0 severe errors, 0 isolation breaches, and 0 2s self-correction flashes,
        # while C0 (without stability window) flashes on all 3 self-corrections.
        self.assertEqual(arm_c["decision_complete_extraction"]["status"], "Passed")
        self.assertEqual(arm_c["explicit_replacement_recognition"]["status"], "Passed")
        self.assertEqual(arm_c["alias_candidate_recall"]["status"], "Passed")
        self.assertEqual(arm_c["homophone_and_alias_disambiguation"]["status"], "Passed")
        self.assertEqual(arm_c["state_lifecycle_settlement"]["status"], "Passed")
        self.assertEqual(arm_c["proactive_reminder_recall"]["status"], "Passed")
        self.assertEqual(arm_c["severe_override_or_stale_errors"]["errors"], 0)
        self.assertEqual(arm_c["isolation_and_cleanup_breaches"]["errors"], 0)
        self.assertEqual(arm_c["flash_retraction_rate"]["numerator"], 0)
        self.assertEqual(arm_c["two_second_self_correction_zero_flash"]["errors"], 0)
        self.assertEqual(layer1["arm_unit_failures"]["C_prime"], [])
        expected_l1 = (
            "Passed"
            if (
                arm_c["quiet_window_restraint"]["false_triggers"] == 0
                and arm_c["proactive_reminder_precision"]["status"] == "Passed"
            )
            else "Failed"
        )
        self.assertEqual(layer1["status"], expected_l1)
        self.assertEqual(arm_c0["two_second_self_correction_zero_flash"]["errors"], 3)

        b_vs_c = layer1["equal_rights_method_comparisons"]["C_prime_vs_B_prime"]
        self.assertTrue(b_vs_c["equal_rights_valid"])
        self.assertEqual(b_vs_c["estimate"]["significance"], "proven_positive")
        self.assertGreaterEqual(b_vs_c["estimate"]["net_gain"], 0.90)
        self.assertGreater(b_vs_c["estimate"]["ci_95"][0], 0.0)

        c1_vs_c0 = layer1["single_factor_ablation_comparisons"]["C1_vs_C0"]
        self.assertTrue(c1_vs_c0["equal_rights_valid"])
        self.assertEqual(c1_vs_c0["estimate"]["significance"], "proven_positive")

        # CLI `--real-engine` smoke on a compact 2-unit synthetic slice.
        mini_ds = copy.deepcopy(self.dataset)
        mini_ds["units"] = [u for u in mini_ds["units"] if u["unit_id"] in {"u-c01-02", "u-c01-11"}]
        mini_ds["dataset_digest"] = ev.canonical_sha256(
            {k: v for k, v in mini_ds.items() if k != "dataset_digest"}
        )
        with tempfile.TemporaryDirectory(prefix="vera-test-real-cli-") as tmp:
            ds_p = Path(tmp) / "mini_timeline.json"
            out_p = Path(tmp) / "real_cli_report.json"
            ds_p.write_text(json.dumps(mini_ds, ensure_ascii=False), encoding="utf-8")
            rc = ev.main(["--dataset", str(ds_p), "--real-engine", "--output", str(out_p)])
            self.assertEqual(rc, 0)
            cli_rep = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertEqual(cli_rep["engine_mode"], "real_production_engine")
            self.assertTrue(cli_rep["scored"])

    def test_m24_scale_benchmark_smoke_isolated_sqlite(self) -> None:
        from tools import benchmark_memory_v31_m24 as bm24

        report = bm24.run_m24_benchmark(scales=(0, 8))
        self.assertEqual(report["schema_version"], "memory_v31_m24_benchmark.v1")
        self.assertIn("qwen_local_asr_eos_p90", report["untested_budgets"])
        self.assertEqual(len(report["scales"]), 2)
        for scale_rep in report["scales"]:
            budgets = scale_rep["budgets"]
            self.assertEqual(budgets["qwen_local_asr_eos_p90"]["status"], "Untested")
            self.assertEqual(budgets["idle_write_locks_per_min"]["observed_write_locks"], 0)
            self.assertIn("peak_rss_mb", scale_rep["resources"])
            self.assertIn("sqlite_total_mb", scale_rep["resources"])


if __name__ == "__main__":
    unittest.main()
