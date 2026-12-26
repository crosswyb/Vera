"""Reproducible offline engineering checks, without capture or paid services.

This does not label the 54-case product acceptance matrix as complete.
Optional --native runs Swift smoke checks without a physical device or a cloud account.
"""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import ci_test_shard

_ORIG_DISCOVER = unittest.defaultTestLoader.discover
_ORIG_RUNNER_RUN = unittest.TextTestRunner.run

def _run_python_suite_parallel(child_env: dict[str, str], jobs: int) -> tuple[bool, int, int, int, int, str]:
    # Share the CI scheduler and file-based reporting without suppressing local Vitest.
    modules = ci_test_shard.discover_test_modules(ROOT)
    scheduled = ci_test_shard.shard_modules_lpt(modules, 1, 1, ROOT)
    result = ci_test_shard.run_python_modules(
        scheduled, repo_root=ROOT, workers=jobs, base_env=child_env, ci=False,
    )
    log = "\n".join(f"=== {entry['module']} ===\n{entry['log']}" for entry in result["results"])
    passed = result["status"] == "passed" and result["tests"] > result["skipped"]
    return passed, result["tests"], result["failures"], result["errors"], result["skipped"], log


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--require-speaker-models", action="store_true")
    parser.add_argument("--speaker-model-dir", default=os.environ.get("VERA_SPEAKER_MODEL_DIR", ""))
    parser.add_argument("--output", type=Path, default=ROOT / ".zsjh/workbench-verification")
    parser.add_argument(
        "--jobs", "--workers",
        type=int,
        default=max(1, min(6, os.cpu_count() or 1)),
        help="Parallel worker count for isolated Python test modules and independent native smokes (1 = serial).",
    )
    args = parser.parse_args()
    jobs = max(1, args.jobs)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        child_env = dict(os.environ)
        state_keys = ("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR")
        output_keys = ("VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT")
        need_state_iso = not any(child_env.get(k, "").strip() for k in state_keys)
        need_output_iso = not any(child_env.get(k, "").strip() for k in output_keys)
        saved_env = {}
        if "VERA_MINUTES_V2" in os.environ:
            saved_env["VERA_MINUTES_V2"] = os.environ.pop("VERA_MINUTES_V2", None)
        child_env.pop("VERA_MINUTES_V2", None)
        if need_state_iso or need_output_iso:
            iso_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="vera-verify-isolated-"))).resolve()
            if need_state_iso:
                iso_state = iso_root / "state"
                iso_state.mkdir(mode=0o700)
                saved_env["VERA_WORKBENCH_STATE_DIR"] = os.environ.get("VERA_WORKBENCH_STATE_DIR")
                child_env["VERA_WORKBENCH_STATE_DIR"] = str(iso_state)
                os.environ["VERA_WORKBENCH_STATE_DIR"] = str(iso_state)
            if need_output_iso:
                iso_out = iso_root / "output"
                iso_out.mkdir(mode=0o700)
                saved_env["VERA_WORKBENCH_OUTPUT_ROOT"] = os.environ.get("VERA_WORKBENCH_OUTPUT_ROOT")
                child_env["VERA_WORKBENCH_OUTPUT_ROOT"] = str(iso_out)
                os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = str(iso_out)

        if saved_env:
            def _restore_env():
                for key, previous in saved_env.items():
                    if previous is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = previous

            stack.callback(_restore_env)

        checks = []
        started = time.monotonic()
        use_in_process = (
            jobs == 1
            or unittest.defaultTestLoader.discover != _ORIG_DISCOVER
            or unittest.TextTestRunner.run != _ORIG_RUNNER_RUN
        )
        if use_in_process:
            stream = io.StringIO()
            # The repository now contains only workbench tests. Discovery includes new
            # regressions automatically, rather than silently omitting new test files.
            suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
            result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
            (output / "workbench-unittest.log").write_text(stream.getvalue(), encoding="utf-8")
            suite_passed = result.wasSuccessful() and result.testsRun > len(result.skipped)
            tests_run, failures_n, errors_n, skipped_n = (
                result.testsRun, len(result.failures), len(result.errors), len(result.skipped),
            )
        else:
            suite_passed, tests_run, failures_n, errors_n, skipped_n, merged_log = _run_python_suite_parallel(
                child_env, jobs,
            )
            (output / "workbench-unittest.log").write_text(merged_log, encoding="utf-8")
        checks.append({"name": "workbench_contracts_and_lifecycle", "status": "passed" if suite_passed else "failed",
                       "tests": tests_run, "failures": failures_n, "errors": errors_n,
                       "skipped": skipped_n,
                       "seconds": round(time.monotonic() - started, 3), "evidence": "workbench-unittest.log"})
        js_scripts = sorted({
            *(ROOT / "static/app").glob("*.js"),
            *(ROOT / "static/app/chunks").glob("*.js"),
        })
        commands = [
            (
                "javascript_syntax_" + script.relative_to(ROOT / "static/app").as_posix().removesuffix(".js").replace("/", "_"),
                ["node", "--check", str(script.relative_to(ROOT))],
            )
            for script in js_scripts
        ]
        commands.append(("tracked_diff_whitespace", ["git", "diff", "--check"]))
        for name, command in commands:
            try:
                value = subprocess.run(command, cwd=ROOT, env=child_env, capture_output=True, text=True, timeout=60)
                (output / (name + ".log")).write_text(value.stdout + value.stderr, encoding="utf-8")
                checks.append({"name": name, "status": "passed" if value.returncode == 0 else "failed", "evidence": name + ".log"})
            except (OSError, subprocess.TimeoutExpired) as exc:
                checks.append({"name": name, "status": "blocked", "reason": type(exc).__name__})
        if args.native or args.require_speaker_models:
            native = ci_test_shard.run_native_smokes(
                repo_root=ROOT, jobs=min(jobs, 4), output_dir=output,
                speaker_model_dir=args.speaker_model_dir,
                require_speaker_models=args.require_speaker_models,
            )
            for entry in native["checks"]:
                checks.append({**entry, "evidence": entry["name"] + ".log"})
    not_covered = ["100-case frozen semantic evaluation", "20-question / 40-claim evidence evaluation",
                   "60-minute audio and sleep/device recovery", "human meeting value acceptance",
                   "clean second-machine installation and distribution", "Tencent bidirectional voice",
                   "speaker-memory human accuracy, minimum hardware and signed Keychain migration",
                   "production web search (DeepSeek, Tavily, Keenable, Exa, Firecrawl, Jina Search, Perplexity Search): "
                   "live commercial authentication, billing, returned content, Chinese coverage and latency",
                   "production search gateway errors including HTTP 402 / HTTP 429 payloads; real self-hosted Firecrawl deployment",
                   "manual native UI acceptance of all seven search providers, consent, probes and cited results",
                   "minutes-v2 24-meeting real blinded historical evaluation (B-layer)",
                   "minutes-v2 & Obsidian real desktop app cold/warm deep links, third-party sync and cloud billing (C-layer)",
                   "minutes-v2 & Obsidian 6-meeting real owner usage acceptance (D-layer)",
                   "minutes-v2 & Obsidian signed Developer ID upgrade, Application Support production migration and full Xcode XCTest (E-layer)"]
    if not any(c["name"] == "native_speaker_real_coreml_required" and c["status"] == "passed" for c in checks):
        not_covered.append("real CoreML speaker inference (pass --speaker-model-dir and --require-speaker-models)")
    report = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "python": sys.version.split()[0],
              "engineering_status": "passed" if all(c["status"] == "passed" for c in checks) else "failed",
              "product_acceptance_status": "not_run", "checks": checks,
              "not_covered": not_covered}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["engineering_status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
