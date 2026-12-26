"""Reproducible offline engineering checks, without capture or paid services.

This does not label the 54-case product acceptance matrix as complete.
Optional --native runs Swift smoke checks without a physical device or a cloud account.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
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

_ORIG_DISCOVER = unittest.defaultTestLoader.discover
_ORIG_RUNNER_RUN = unittest.TextTestRunner.run

_PY_WORKER_CODE = """
import io, json, sys, unittest
stream = io.StringIO()
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
payload = {
    "tests": result.testsRun,
    "failures": len(result.failures),
    "errors": len(result.errors),
    "skipped": len(result.skipped),
    "ok": result.wasSuccessful(),
    "log": stream.getvalue(),
}
sys.stdout.write(json.dumps(payload, ensure_ascii=False))
"""

# Modules that compile native Swift helpers or spin heavy runtime loops start first
# under longest-processing-time (LPT) scheduling to eliminate tail stragglers.
_PRIORITY_TEST_MODULES = (
    "tests.test_v4_w04_finished_memory",
    "tests.test_memory_learning_quality_runtime",
    "tests.test_workbench_ask_session",
    "tests.test_memory_learning_quality_product_replay",
    "tests.test_business_memory_runtime",
)


def _run_python_suite_parallel(child_env: dict[str, str], jobs: int) -> tuple[bool, int, int, int, int, str]:
    test_files = sorted((ROOT / "tests").glob("test_*.py"))
    priority_rank = {name: idx for idx, name in enumerate(_PRIORITY_TEST_MODULES)}
    modules = [f"tests.{tf.stem}" for tf in test_files]
    size_by_mod = {f"tests.{tf.stem}": tf.stat().st_size for tf in test_files}
    scheduled = sorted(
        modules,
        key=lambda mod: (priority_rank.get(mod, len(priority_rank)), -size_by_mod[mod], mod),
    )

    def run_module(mod: str) -> tuple[str, dict]:
        with tempfile.TemporaryDirectory(prefix="vera-verify-mod-") as worker_tmp:
            w_root = Path(worker_tmp).resolve()
            w_state = w_root / "state"
            w_out = w_root / "output"
            w_state.mkdir(mode=0o700)
            w_out.mkdir(mode=0o700)
            env = {
                **child_env,
                "VERA_WORKBENCH_STATE_DIR": str(w_state),
                "VERA_WORKBENCH_OUTPUT_ROOT": str(w_out),
            }
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", _PY_WORKER_CODE, mod],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=240,
                )
            except subprocess.TimeoutExpired as exc:
                return mod, {
                    "tests": 0, "failures": 0, "errors": 1, "skipped": 0, "ok": False,
                    "log": f"=== {mod} ===\nTIMEOUT after {exc.timeout}s\n",
                }
            if proc.returncode != 0 or not proc.stdout.strip():
                return mod, {
                    "tests": 0, "failures": 0, "errors": 1, "skipped": 0, "ok": False,
                    "log": f"=== {mod} (exit {proc.returncode}) ===\n{proc.stdout}\n{proc.stderr}\n",
                }
            try:
                data = json.loads(proc.stdout)
            except json.JSONDecodeError:
                return mod, {
                    "tests": 0, "failures": 0, "errors": 1, "skipped": 0, "ok": False,
                    "log": f"=== {mod} (malformed worker output) ===\n{proc.stdout}\n{proc.stderr}\n",
                }
            return mod, data

    results_by_mod: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_module, mod) for mod in scheduled]
        for fut in as_completed(futures):
            mod, data = fut.result()
            results_by_mod[mod] = data

    total_tests = total_failures = total_errors = total_skipped = 0
    all_ok = True
    logs: list[str] = []
    for mod in sorted(modules):
        data = results_by_mod[mod]
        total_tests += int(data.get("tests", 0))
        total_failures += int(data.get("failures", 0))
        total_errors += int(data.get("errors", 0))
        total_skipped += int(data.get("skipped", 0))
        if not data.get("ok"):
            all_ok = False
        logs.append(f"=== {mod} ===\n{data.get('log', '')}")
    passed = all_ok and total_tests > total_skipped and total_failures == 0 and total_errors == 0
    return passed, total_tests, total_failures, total_errors, total_skipped, "\n".join(logs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--require-speaker-models", action="store_true")
    parser.add_argument("--speaker-model-dir", default=os.environ.get("VERA_SPEAKER_MODEL_DIR", ""))
    parser.add_argument("--output", type=Path, default=ROOT / ".zsjh/workbench-verification")
    parser.add_argument(
        "--jobs",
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
        if args.native:
            speaker_engine_cmd = ["/bin/zsh", "native/scripts/test-speaker-local-engine.sh"]
            if args.speaker_model_dir:
                speaker_engine_cmd.append(args.speaker_model_dir)
            commands.extend([("native_framework_free_smoke", ["/bin/zsh", "native/scripts/smoke.sh"]),
                             ("native_speaker_vault_and_feed", ["/bin/zsh", "native/scripts/test-speaker-native.sh"]),
                             ("native_cloud_asr_stub", ["/bin/zsh", "native/scripts/test-cloud-asr.sh"]),
                             ("native_realtime_asr_enhancement", ["/bin/zsh", "native/scripts/test-realtime-asr.sh"]),
                             ("native_speaker_matcher", ["/bin/zsh", "native/scripts/test-speaker-matcher.sh"]),
                             ("native_speaker_local_engine", speaker_engine_cmd),
                             ("native_speaker_vault_receipts", ["/bin/zsh", "native/scripts/test-speaker-vault-wire.sh",
                                                                sys.executable, str(ROOT)]),
                             ("native_speaker_archive_range", ["/bin/zsh", "native/scripts/test-speaker-a32-archive.sh",
                                                               sys.executable, str(ROOT)]),
                             ("native_speaker_qa_vault_inventory", ["/bin/zsh", "native/scripts/test-speaker-qa-vault.sh",
                                                                     sys.executable, str(ROOT)]),
                             ("native_speaker_cleanup_only", ["/bin/zsh", "native/scripts/test-speaker-cleanup-only.sh",
                                                              sys.executable, str(ROOT)]),
                             ("native_capture_finish_recovery", ["/bin/zsh", "native/scripts/test-capture-finish.sh"]),
                             ("native_release_check", ["/bin/zsh", "native/scripts/test-release-check.sh"]),
                             ("native_update_install", ["/bin/zsh", "native/scripts/test-update-install.sh"])])
            if args.require_speaker_models:
                commands.append(("native_speaker_real_coreml_required", [
                    "/bin/zsh",
                    "native/scripts/test-speaker-local-engine.sh",
                    args.speaker_model_dir or "__MISSING_REQUIRED_MODEL_DIR__",
                    "--require-models",
                ]))
        def _run_command(item: tuple[str, list[str]]) -> dict:
            name, command = item
            try:
                # The first native smoke compiles the Swift package on a cold runner.
                timeout = 240 if name in {"native_framework_free_smoke", "native_speaker_local_engine", "native_speaker_real_coreml_required", "native_capture_finish_recovery"} else 60
                value = subprocess.run(command, cwd=ROOT, env=child_env, capture_output=True, text=True, timeout=timeout)
                (output / (name + ".log")).write_text(value.stdout + value.stderr, encoding="utf-8")
                return {"name": name, "status": "passed" if value.returncode == 0 else "failed", "evidence": name + ".log"}
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"name": name, "status": "blocked", "reason": type(exc).__name__}

        if jobs == 1 or len(commands) <= 1:
            for item in commands:
                checks.append(_run_command(item))
        else:
            # Scripts invoking SwiftPM (`native/.build`) stay serialized to avoid SwiftPM's
            # build-database lock; self-contained mktemp smokes run concurrently.
            swiftpm_names = {
                "native_framework_free_smoke",
                "native_speaker_local_engine",
                "native_speaker_real_coreml_required",
            }
            ordered_results: dict[str, dict] = {}
            parallel_items = [item for item in commands if item[0] not in swiftpm_names]
            serial_items = [item for item in commands if item[0] in swiftpm_names]
            native_workers = max(1, min(4, jobs))
            with ThreadPoolExecutor(max_workers=native_workers) as pool:
                future_map = {pool.submit(_run_command, item): item[0] for item in parallel_items}
                for item in serial_items:
                    ordered_results[item[0]] = _run_command(item)
                for fut in as_completed(future_map):
                    name = future_map[fut]
                    ordered_results[name] = fut.result()
            for name, _ in commands:
                checks.append(ordered_results[name])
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
    if args.native and not args.speaker_model_dir:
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
