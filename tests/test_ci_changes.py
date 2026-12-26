"""Unit tests for tools/ci_changes.py path classifier and fail-open behavior."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools import ci_changes, ci_test_shard

ROOT = Path(__file__).resolve().parents[1]


class CiChangesTests(unittest.TestCase):
    def test_force_full_enables_all_scopes(self):
        res = ci_changes.classify_paths(["README.md"], force_full=True)
        self.assertTrue(res["frontend"])
        self.assertTrue(res["python"])
        self.assertTrue(res["native"])
        self.assertTrue(res["darwin_python"])
        self.assertEqual(res["reason"], "forced_full")

    def test_workflow_or_requirements_or_ci_tools_force_full(self):
        for trigger in (
            ".github/workflows/workbench-checks.yml",
            "requirements-workbench.txt",
            "tools/ci_changes.py",
            "tools/ci_test_shard.py",
            "tools/verify_meeting_workbench.py",
        ):
            with self.subTest(trigger=trigger):
                res = ci_changes.classify_paths([trigger])
                self.assertTrue(all(res[k] for k in ci_changes.SCOPES), res)
                self.assertEqual(res["reason"], "ci_or_dependency_change")

    def test_docs_only_skips_all_heavy_jobs(self):
        res = ci_changes.classify_paths(["README.md", "docs/notes.md", ".gitignore"])
        self.assertFalse(any(res[k] for k in ci_changes.SCOPES), res)
        self.assertEqual(res["reason"], "docs_or_metadata_only")

    def test_frontend_only_enables_python_contracts_and_skips_macos(self):
        res = ci_changes.classify_paths(["frontend/src/App.tsx", "static/app/main.js"])
        self.assertTrue(res["frontend"])
        self.assertTrue(res["python"])
        self.assertFalse(res["native"])
        self.assertFalse(res["darwin_python"])

    def test_pure_cross_platform_python_skips_macos_and_frontend(self):
        for path in (
            "live_api.py",
            "live/obsidian_api.py",
            "live/claim_audit.py",
            "tests/test_workbench_claim_audit.py",
            "tests/test_v4_w04_finished_memory_reuse.py",
        ):
            with self.subTest(path=path):
                res = ci_changes.classify_paths([path])
                self.assertFalse(res["frontend"])
                self.assertTrue(res["python"])
                self.assertFalse(res["native"])
                self.assertFalse(res["darwin_python"])
                self.assertNotEqual(res["reason"], "unknown_paths_fail_open")

    def test_macos_audio_acl_speaker_python_enables_darwin_python_without_native(self):
        for path in (
            "live/workbench_audio_codec.py",
            "live/local_files.py",
            "live/speaker_profiles.py",
            "live/obsidian_files.py",
            "live/obsidian_relations.py",
            "live/meeting_storage.py",
            "tools/release_privacy.py",
        ):
            with self.subTest(path=path):
                res = ci_changes.classify_paths([path])
                self.assertTrue(res["python"])
                self.assertTrue(res["darwin_python"])
                self.assertFalse(res["native"])
                self.assertFalse(res["frontend"])

    def test_darwin_python_test_paths_exact_parity_with_ci_test_shard(self):
        expected = frozenset(f"{mod.replace('.', '/')}.py" for mod in ci_test_shard.DARWIN_ONLY_MODULES)
        self.assertEqual(ci_changes.DARWIN_PYTHON_TEST_PATHS, expected)
        for path in sorted(expected):
            with self.subTest(path=path):
                res = ci_changes.classify_paths([path])
                self.assertTrue(res["darwin_python"], res)
                self.assertFalse(res["python"], res)
                self.assertFalse(res["native"], res)
                self.assertFalse(res["frontend"], res)

    def test_cli_script_invocation_imports_ci_test_shard_cleanly(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools/ci_changes.py"), "--full"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["reason"], "forced_full")
        self.assertTrue(all(payload[k] for k in ci_changes.SCOPES))

    def test_native_swift_enables_native_and_darwin_python(self):
        res = ci_changes.classify_paths(["native/Sources/AudioCore/AudioEvent.swift"])
        self.assertTrue(res["native"])
        self.assertTrue(res["darwin_python"])
        self.assertFalse(res["frontend"])
        self.assertFalse(res["python"])

    def test_native_scripts_and_metadata_consumed_by_linux_contracts(self):
        for path in (
            "native/scripts/publish-release.py", "native/scripts/probe_desktop_backend.py",
            "native/scripts/sign-distribution.py", "native/DesktopInfo.plist",
        ):
            with self.subTest(path=path):
                result = ci_changes.classify_paths([path])
                self.assertTrue(result["python"])
                self.assertTrue(result["native"])
                self.assertTrue(result["darwin_python"])
                self.assertFalse(result["frontend"])

    def test_desktop_host_swift_also_enables_python_contract_suite(self):
        res = ci_changes.classify_paths(["native/Sources/DesktopHost/DesktopHost.swift"])
        self.assertTrue(res["native"])
        self.assertTrue(res["darwin_python"])
        self.assertTrue(res["python"])
        self.assertFalse(res["frontend"])

    def test_unknown_top_level_path_fails_open(self):
        res = ci_changes.classify_paths(["docs/readme.md", "new_subsystem/config.toml"])
        self.assertTrue(all(res[k] for k in ci_changes.SCOPES), res)
        self.assertEqual(res["reason"], "unknown_paths_fail_open")
        self.assertEqual(res["unknown_paths"], ["new_subsystem/config.toml"])

    def test_cli_git_diff_and_github_output_and_invalid_ref_fail_open(self):
        with tempfile.TemporaryDirectory(prefix="vera-ci-changes-") as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {
                "GIT_AUTHOR_NAME": "Vera Contributors",
                "GIT_AUTHOR_EMAIL": "dev@vera.invalid",
                "GIT_COMMITTER_NAME": "Vera Contributors",
                "GIT_COMMITTER_EMAIL": "dev@vera.invalid",
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "frontend").mkdir()
            (repo / "frontend/app.ts").write_text("export const a = 1;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, env=env, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / "frontend/app.ts").write_text("export const a = 2;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "fe edit"], cwd=repo, env=env, check=True)

            out_file = Path(tmp) / "gh_output.txt"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = ci_changes.main([
                    "--repo-root", str(repo),
                    "--base", base_sha,
                    "--head", "HEAD",
                    "--github-output", str(out_file),
                ])
            self.assertEqual(rc, 0)
            lines = dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines())
            self.assertEqual(lines["frontend"], "true")
            self.assertEqual(lines["python"], "true")
            self.assertEqual(lines["native"], "false")
            self.assertEqual(lines["darwin_python"], "false")

            # Missing base ref must fail open cleanly (all true, exit 0)
            out_fail = Path(tmp) / "gh_fail_open.txt"
            with contextlib.redirect_stdout(io.StringIO()):
                rc_bad = ci_changes.main([
                    "--repo-root", str(repo),
                    "--base", "0000000000000000000000000000000000000000",
                    "--head", "HEAD",
                    "--github-output", str(out_fail),
                ])
            self.assertEqual(rc_bad, 0)
            lines_bad = dict(line.split("=", 1) for line in out_fail.read_text(encoding="utf-8").splitlines())
            for scope in ci_changes.SCOPES:
                self.assertEqual(lines_bad[scope], "true")
            self.assertTrue(lines_bad["reason"].startswith("git_diff_fail_open:"))


if __name__ == "__main__":
    unittest.main()
