"""Unit tests for tools/ci_test_shard.py partitioning, LPT sharding, and native smoke scheduling."""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tools import ci_test_shard

ROOT = Path(__file__).resolve().parents[1]


class CiTestShardTests(unittest.TestCase):
    def test_darwin_and_linux_exact_disjoint_cover_of_all_discovered_tests(self):
        all_mods = ci_test_shard.discover_test_modules(ROOT)
        linux_mods = ci_test_shard.filter_modules_for_platform(all_mods, "linux")
        darwin_mods = ci_test_shard.filter_modules_for_platform(all_mods, "darwin")

        self.assertGreaterEqual(len(all_mods), 127)
        self.assertEqual(set(darwin_mods), set(ci_test_shard.DARWIN_ONLY_MODULES))
        self.assertEqual(set(linux_mods) & set(darwin_mods), set())
        self.assertEqual(set(linux_mods) | set(darwin_mods), set(all_mods))
        # New tests land on Linux automatically by default.
        self.assertIn("tests.test_ci_changes", linux_mods)
        self.assertIn("tests.test_ci_test_shard", linux_mods)
        # Live-verified Darwin-only modules (Accelerate vDSP, macOS path/APFS identity).
        for darwin_mod in (
            "tests.test_performance_optimizations",
            "tests.test_minutes_round3_remediation",
            "tests.test_obsidian_crossmeeting",
        ):
            self.assertIn(darwin_mod, darwin_mods)
            self.assertNotIn(darwin_mod, linux_mods)

    def test_lpt_four_way_sharding_is_deterministic_disjoint_and_complete(self):
        all_mods = ci_test_shard.discover_test_modules(ROOT)
        linux_mods = ci_test_shard.filter_modules_for_platform(all_mods, "linux")
        shards = [ci_test_shard.shard_modules_lpt(linux_mods, i, 4, ROOT) for i in range(1, 5)]
        shards_repeat = [ci_test_shard.shard_modules_lpt(linux_mods, i, 4, ROOT) for i in range(1, 5)]
        self.assertEqual(shards, shards_repeat)

        flattened = [mod for bucket in shards for mod in bucket]
        self.assertEqual(len(flattened), len(linux_mods))
        self.assertEqual(set(flattened), set(linux_mods))
        for bucket in shards:
            self.assertGreater(len(bucket), 0)

    def test_invalid_shard_specs_raise(self):
        for bad in ("0/4", "5/4", "1/0", "abc", "1/2/3"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ci_test_shard.parse_shard_spec(bad)

    def test_native_smoke_specs_match_verify_meeting_workbench(self):
        verify_src = (ROOT / "tools/verify_meeting_workbench.py").read_text(encoding="utf-8")
        verify_names = set(re.findall(r'"(native_[a-z0-9_]+)"', verify_src))
        # Exclude the optional --require-speaker-models check.
        verify_names.discard("native_speaker_real_coreml_required")

        chain, independent = ci_test_shard.native_smoke_specs(ROOT)
        shard_names = [name for name, _ in chain] + [name for name, _ in independent]
        self.assertEqual(len(shard_names), 11)
        self.assertEqual(set(shard_names), verify_names)
        self.assertEqual([name for name, _ in chain], ["native_framework_free_smoke", "native_speaker_local_engine"])

    def test_run_python_modules_isolates_state_and_reports_failures(self):
        with tempfile.TemporaryDirectory(prefix="vera-ci-shard-test-") as tmp:
            repo = Path(tmp)
            tests_dir = repo / "tests"
            tests_dir.mkdir()
            (tests_dir / "__init__.py").write_text("", encoding="utf-8")
            (tests_dir / "test_ok_iso.py").write_text(
                "import os, sys, unittest\n"
                "from pathlib import Path\n"
                "class OkTest(unittest.TestCase):\n"
                "    def test_env_isolated_and_stdout_noise_safe(self):\n"
                "        print('noise {\"not\": \"worker_payload\"}')\n"
                "        sys.stdout.flush()\n"
                "        self.assertTrue(Path(os.environ['VERA_WORKBENCH_STATE_DIR']).is_dir())\n"
                "        self.assertTrue(Path(os.environ['VERA_WORKBENCH_OUTPUT_ROOT']).is_dir())\n"
                "        self.assertEqual(os.environ.get('VERA_SKIP_VITEST_SUBPROCESS'), '1')\n",
                encoding="utf-8",
            )
            (tests_dir / "test_bad_iso.py").write_text(
                "import unittest\n"
                "class BadTest(unittest.TestCase):\n"
                "    def test_fail(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            ok_res = ci_test_shard.run_python_modules(["tests.test_ok_iso"], repo_root=repo, workers=2)
            self.assertEqual(ok_res["status"], "passed")
            self.assertEqual(ok_res["tests"], 1)

            bad_res = ci_test_shard.run_python_modules(
                ["tests.test_ok_iso", "tests.test_bad_iso"], repo_root=repo, workers=2
            )
            self.assertEqual(bad_res["status"], "failed")
            self.assertEqual(bad_res["failures"], 1)
            self.assertEqual(len(bad_res["failed_modules"]), 1)

    def test_run_native_smokes_serializes_swiftpm_chain_and_propagates_failure(self):
        events: list[tuple[str, str]] = []
        lock = threading.Lock()

        def fake_runner(name, command, repo_root, timeout, base_env):
            with lock:
                events.append(("start", name))
            if name == "native_framework_free_smoke":
                time.sleep(0.05)
            else:
                time.sleep(0.01)
            with lock:
                events.append(("end", name))
            return {
                "name": name,
                "status": "failed" if name == "native_release_check" else "passed",
                "returncode": 1 if name == "native_release_check" else 0,
                "seconds": 0.01,
                "output": f"log for {name}\n",
            }

        with tempfile.TemporaryDirectory(prefix="vera-ci-nat-") as tmp:
            res = ci_test_shard.run_native_smokes(
                repo_root=ROOT,
                jobs=2,
                timeout=60,
                output_dir=Path(tmp),
                runner=fake_runner,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(len(res["checks"]), 11)
            self.assertEqual([c["name"] for c in res["failed_checks"]], ["native_release_check"])
            end_smoke_idx = events.index(("end", "native_framework_free_smoke"))
            start_local_idx = events.index(("start", "native_speaker_local_engine"))
            self.assertLess(end_smoke_idx, start_local_idx)
            self.assertTrue((Path(tmp) / "native_release_check.log").is_file())


if __name__ == "__main__":
    unittest.main()
