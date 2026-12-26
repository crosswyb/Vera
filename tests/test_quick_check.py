"""Unit tests for tools/quick_check.py AST mapping, parallel execution, and isolation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from live import claim_audit
from tools import quick_check


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class QuickCheckAstMappingTests(unittest.TestCase):
    def _build_synthetic_repo(self, root: Path) -> Path:
        _write(root / "live" / "__init__.py", "")
        _write(root / "live" / "alpha.py", "VALUE = 1\n")
        _write(
            root / "live" / "beta.py",
            "from live.alpha import VALUE\n\ndef compute():\n    return VALUE + 1\n",
        )
        _write(
            root / "live" / "gamma.py",
            "from . import beta\n\ndef run():\n    return beta.compute()\n",
        )
        _write(root / "live" / "orphan_mod.py", "def alone():\n    return 42\n")
        _write(root / "tools" / "helper_cli.py", "def ok():\n    return True\n")
        _write(root / "tests" / "__init__.py", "")
        _write(
            root / "tests" / "test_gamma.py",
            "import unittest\nfrom live.gamma import run\n\n"
            "class GammaTest(unittest.TestCase):\n"
            "    def test_ok(self):\n        self.assertEqual(run(), 2)\n",
        )
        _write(
            root / "tests" / "test_orphan_mod.py",
            "import unittest\n\n"
            "class OrphanStemTest(unittest.TestCase):\n"
            "    def test_stem(self):\n        self.assertTrue(True)\n",
        )
        _write(
            root / "tests" / "test_helper_cli.py",
            "import unittest\nfrom tools import helper_cli\n\n"
            "class HelperTest(unittest.TestCase):\n"
            "    def test_helper(self):\n        self.assertTrue(helper_cli.ok())\n",
        )
        _write(
            root / "tests" / "test_workbench_frontend_contract.py",
            "import os, unittest\n\n"
            "class FrontendContract(unittest.TestCase):\n"
            "    def test_skip_flag(self):\n"
            "        self.assertIn(os.environ.get('VERA_SKIP_VITEST_SUBPROCESS'), (None, '1'))\n",
        )
        return root

    def test_ast_graph_maps_direct_transitive_relative_and_stem_matches(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._build_synthetic_repo(Path(td).resolve())

            # Transitive chain: live/alpha.py -> live/beta.py -> live/gamma.py -> tests/test_gamma.py
            tests_alpha, graph_ms = quick_check.resolve_affected_tests(
                root, ["live/alpha.py"], use_cache=False
            )
            self.assertEqual(tests_alpha, ["tests/test_gamma.py"])
            self.assertGreaterEqual(graph_ms, 0.0)

            # Relative import: live/beta.py -> live/gamma.py (from . import beta) -> tests/test_gamma.py
            tests_beta, _ = quick_check.resolve_affected_tests(root, ["live/beta.py"], use_cache=True)
            self.assertEqual(tests_beta, ["tests/test_gamma.py"])

            # Stem affinity when module is not directly imported by its test
            tests_orphan, _ = quick_check.resolve_affected_tests(root, ["live/orphan_mod.py"], use_cache=True)
            self.assertEqual(tests_orphan, ["tests/test_orphan_mod.py"])

            # `from tools import helper_cli` resolves to tools/helper_cli.py
            tests_tool, _ = quick_check.resolve_affected_tests(root, ["tools/helper_cli.py"], use_cache=True)
            self.assertEqual(tests_tool, ["tests/test_helper_cli.py"])

            # Editing a test file directly selects that test file
            tests_direct, _ = quick_check.resolve_affected_tests(root, ["tests/test_gamma.py"], use_cache=True)
            self.assertEqual(tests_direct, ["tests/test_gamma.py"])

            # Non-Python frontend file maps to frontend contract test
            tests_fe, _ = quick_check.resolve_affected_tests(root, ["frontend/src/App.tsx"], use_cache=True)
            self.assertEqual(tests_fe, ["tests/test_workbench_frontend_contract.py"])

    def test_non_imported_release_and_build_dependencies_select_real_contracts(self):
        for source, target in (
            ("native/DesktopInfo.plist", "release_build"),
            ("native/scripts/sign-distribution.py", "sign_distribution_parallel"),
            ("native/scripts/probe_desktop_backend.py", "release_publish_perf"),
            ("native/scripts/publish-release.py", "release_publish"),
            ("native/scripts/publish-release.py", "release_publish_perf"),
            ("native/scripts/package-distribution.sh", "package_distribution"),
            ("native/scripts/build-desktop.sh", "build_fingerprint"),
            ("tools/build_speaker_qa_app.py", "speaker_qa_packaging"),
            ("tools/test_build_speaker_qa_app.py", "speaker_qa_packaging"),
        ):
            with self.subTest(source=source, target=target):
                selected, _ = quick_check.resolve_affected_tests(quick_check.REPO_ROOT, [source])
                self.assertIn(f"tests/test_{target}.py", selected)

    def test_hub_damping_and_transitive_override(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _write(root / "live" / "__init__.py", "")
            _write(root / "tests" / "__init__.py", "")
            _write(root / "live" / "leaf.py", "X = 1\n")
            # Build a facade hub importing 13 modules (above _HUB_OUT_DEGREE = 12).
            hub_imports = ["from live import leaf"]
            for i in range(13):
                _write(root / "live" / f"part_{i}.py", f"V = {i}\n")
                hub_imports.append(f"from live import part_{i}")
            _write(root / "live" / "app_hub.py", "\n".join(hub_imports) + "\n")
            _write(
                root / "tests" / "test_leaf_direct.py",
                "import unittest\nfrom live import leaf\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
            )
            _write(
                root / "tests" / "test_unrelated_via_hub.py",
                "import unittest\nfrom live import app_hub\nclass T(unittest.TestCase):\n    def test_h(self): pass\n",
            )

            default_tests, _ = quick_check.resolve_affected_tests(
                root, ["live/leaf.py"], transitive=False, use_cache=False
            )
            self.assertEqual(default_tests, ["tests/test_leaf_direct.py"])

            full_tests, _ = quick_check.resolve_affected_tests(
                root, ["live/leaf.py"], transitive=True, use_cache=False
            )
            self.assertEqual(
                full_tests,
                ["tests/test_leaf_direct.py", "tests/test_unrelated_via_hub.py"],
            )

            # Editing the hub itself still expands its direct test dependents.
            hub_tests, _ = quick_check.resolve_affected_tests(
                root, ["live/app_hub.py"], transitive=False, use_cache=False
            )
            self.assertEqual(hub_tests, ["tests/test_unrelated_via_hub.py"])

    def test_list_dry_run_and_git_diff_detection(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._build_synthetic_repo(Path(td).resolve())
            subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
            _git(root, "config", "user.name", "Vera Contributors")
            _git(root, "config", "user.email", "dev@vera.invalid")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "initial synthetic repo")

            # Clean repo -> 0 changed files -> --list outputs empty list.
            proc = subprocess.run(
                [sys.executable, str(quick_check.REPO_ROOT / "tools/quick_check.py"), "--root", str(root), "--list", "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["tests"], [])
            self.assertTrue(payload["skip_vitest"])

            # Modify live/alpha.py -> detected via git status and mapped to tests/test_gamma.py without running tests.
            _write(root / "live" / "alpha.py", "VALUE = 2\n")
            proc2 = subprocess.run(
                [sys.executable, str(quick_check.REPO_ROOT / "tools/quick_check.py"), "--root", str(root), "--list"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc2.stdout.strip().splitlines(), ["tests/test_gamma.py"])


class QuickCheckExecutionAndEnvTests(unittest.TestCase):
    def test_should_skip_vitest_toggle(self):
        self.assertTrue(quick_check.should_skip_vitest([]))
        self.assertTrue(quick_check.should_skip_vitest(["live/claim_audit.py", "tools/quick_check.py"]))
        self.assertFalse(quick_check.should_skip_vitest(["live/claim_audit.py"], with_vitest=True))
        self.assertFalse(quick_check.should_skip_vitest(["frontend/src/App.tsx"]))
        self.assertFalse(quick_check.should_skip_vitest(["live/a.py", "frontend/package.json"]))

    def test_parallel_execution_isolates_env_and_respects_vitest_toggle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            marker_dir = root / "markers"
            marker_dir.mkdir()
            _write(root / "tests" / "__init__.py", "")

            for idx in (1, 2):
                _write(
                    root / "tests" / f"test_iso_{idx}.py",
                    f"""import json, os, tempfile, unittest
from pathlib import Path

class IsoTest{idx}(unittest.TestCase):
    def test_env(self):
        state = os.environ.get("VERA_WORKBENCH_STATE_DIR", "")
        out = os.environ.get("VERA_WORKBENCH_OUTPUT_ROOT", "")
        skip = os.environ.get("VERA_SKIP_VITEST_SUBPROCESS")
        tmp_prefix = str(Path(tempfile.gettempdir()).resolve())
        self.assertTrue(state.startswith(tmp_prefix), state)
        self.assertTrue(out.startswith(tmp_prefix), out)
        self.assertTrue(Path(state).is_dir())
        self.assertTrue(Path(out).is_dir())
        self.assertIsNone(os.environ.get("ZSJH_WORKBENCH_STATE_DIR"))
        self.assertIsNone(os.environ.get("ZSJH_WORKBENCH_OUTPUT_ROOT"))
        Path({str(marker_dir)!r}).joinpath("m{idx}.json").write_text(
            json.dumps({{"pid": os.getpid(), "state": state, "out": out, "skip": skip}}),
            encoding="utf-8",
        )
""",
                )

            with patch.dict(
                os.environ,
                {
                    "VERA_WORKBENCH_STATE_DIR": "/nonexistent/production-state",
                    "VERA_WORKBENCH_OUTPUT_ROOT": "/nonexistent/production-output",
                    "ZSJH_WORKBENCH_STATE_DIR": "/nonexistent/legacy-state",
                },
            ):
                report = quick_check.run_tests(
                    root,
                    ["tests/test_iso_1.py", "tests/test_iso_2.py"],
                    workers=2,
                    skip_vitest=True,
                )
            self.assertTrue(report["passed"], report)
            self.assertEqual(report["workers"], 2)
            self.assertEqual(report["total_tests"], 2)
            self.assertEqual(report["failures"], 0)
            self.assertEqual(report["errors"], 0)

            m1 = json.loads((marker_dir / "m1.json").read_text(encoding="utf-8"))
            m2 = json.loads((marker_dir / "m2.json").read_text(encoding="utf-8"))
            # Each module got its own distinct isolated temp dirs and cleanup removed them afterward.
            self.assertNotEqual(m1["state"], m2["state"])
            self.assertNotEqual(m1["out"], m2["out"])
            self.assertEqual(m1["skip"], "1")
            self.assertEqual(m2["skip"], "1")
            self.assertFalse(Path(m1["state"]).exists())
            self.assertFalse(Path(m2["state"]).exists())

            # When skip_vitest=False (--with-vitest or frontend/ changed), env var is cleared even if caller set it.
            with patch.dict(os.environ, {"VERA_SKIP_VITEST_SUBPROCESS": "1"}):
                report2 = quick_check.run_tests(
                    root,
                    ["tests/test_iso_1.py"],
                    workers=1,
                    skip_vitest=False,
                )
            self.assertTrue(report2["passed"], report2)
            m1_after = json.loads((marker_dir / "m1.json").read_text(encoding="utf-8"))
            self.assertIsNone(m1_after["skip"])

    def test_failure_propagates_nonzero_exit_code_and_all_mode_discovers_tests(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_pass.py",
                "import unittest\nclass P(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
            )
            _write(
                root / "tests" / "test_fail.py",
                "import unittest\nclass F(unittest.TestCase):\n    def test_bad(self): self.assertEqual(1, 2)\n",
            )

            proc = subprocess.run(
                [sys.executable, str(quick_check.REPO_ROOT / "tools/quick_check.py"), "--root", str(root), "--all", "--workers", "2", "--json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["total_modules"], 2)
            self.assertEqual(payload["failures"], 1)


class ClaimAuditSchemaCacheTests(unittest.TestCase):
    def test_stage3_schema_json_is_cached_and_matches_model_json_schema(self):
        claim_audit._audit_adjudicate_schema_json.cache_clear()
        expected = json.dumps(claim_audit.AuditAdjudicateOutput.model_json_schema(), ensure_ascii=False)
        with patch.object(
            claim_audit.AuditAdjudicateOutput,
            "model_json_schema",
            wraps=claim_audit.AuditAdjudicateOutput.model_json_schema,
        ) as spy:
            first = claim_audit._audit_adjudicate_schema_json()
            second = claim_audit._audit_adjudicate_schema_json()
            self.assertEqual(first, expected)
            self.assertIs(first, second)
            self.assertEqual(spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
