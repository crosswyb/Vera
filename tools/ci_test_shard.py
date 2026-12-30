"""Deterministic Python test sharding and bounded-parallel native smoke runner for CI.

Partitions `tests/test_*.py` cleanly into:
- Linux cross-platform modules (all modules except `DARWIN_ONLY_MODULES`, including
  any newly added test file automatically), LPT-packed across `--shard i/N`.
- Darwin-only modules (`DARWIN_ONLY_MODULES`, modules requiring macOS
  Core Audio `afconvert`, Accelerate `vDSP`, Darwin ACLs, `hdiutil`/`codesign`,
  `DesktopHost` swiftc probe, `Application Support` path derivation, or APFS checks).

Also runs the native Swift smoke scripts from `tools/verify_meeting_workbench.py`
using a pre-warmed `native/build/smoke-cache` and bounded concurrency (`--jobs 2`, `--timeout 240`).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Exact 10 test modules that exercise macOS-only primitives (Core Audio afconvert,
# Accelerate vDSP, Darwin chmod +a ACLs, hdiutil/codesign packaging, Swift DesktopHost
# probe compilation, macOS Application Support path derivation, or APFS checks).
DARWIN_ONLY_MODULES: tuple[str, ...] = (
    "tests.test_audio_archive_integration",
    "tests.test_darwin_platform_contracts",
    "tests.test_merged_meeting_audio",
    "tests.test_package_distribution",
    "tests.test_private_state_directory",
    "tests.test_speaker_live_match_qa",
    "tests.test_speaker_match_qa",
    "tests.test_speaker_profiles",
    "tests.test_speaker_qa_packaging",
    "tests.test_v4_w04_finished_memory",
    "tests.test_workbench_audio_codec",
)
DARWIN_ONLY_SET = frozenset(DARWIN_ONLY_MODULES)

# Known heavy runtime modules get extra LPT weight (grounded in measured Ubuntu/macOS CI
# timings from Run 51926766992) so they distribute evenly across Linux/Darwin shards.
HEAVY_MODULE_WEIGHTS: dict[str, int] = {
    "tests.test_memory_learning_quality_runtime": 305_000,
    "tests.test_meeting_archive": 300_000,
    "tests.test_workbench_ask_session": 183_000,
    "tests.test_provider_settings": 178_000,
    "tests.test_workbench_audio_import": 158_000,
    "tests.test_speaker_local": 155_000,
    "tests.test_memory_learning_quality_product_replay": 144_000,
    "tests.test_obsidian_crossmeeting": 121_000,
    "tests.test_speaker_confirmed_evidence": 117_000,
    "tests.test_transcript_reading_archive": 105_000,
    "tests.test_workbench_execution": 100_000,
    "tests.test_obsidian_vault": 99_000,
    "tests.test_meeting_model_consent": 88_000,
    "tests.test_workbench_detection_strategies": 86_000,
    "tests.test_detection_review_resolution": 81_000,
    "tests.test_minutes_round3_remediation": 74_000,
    "tests.test_live_workbench": 60_000,
    "tests.test_speaker_attribution": 59_000,
    "tests.test_50wh_claim_minutes_ask": 50_000,
    "tests.test_50wh_speaker_local": 45_000,
    "tests.test_50wh_obsidian_vault": 45_000,
    "tests.test_50wh_business_memory": 45_000,
    "tests.test_50wh_sqlite_workers": 45_000,
    "tests.test_50wh_network_api": 45_000,
    "tests.test_speech_sessions": 45_000,
    "tests.test_workbench_research_progress": 40_000,
    "tests.test_workbench_claim_audit": 40_000,
    "tests.test_detection_recovery": 40_000,
    "tests.test_clean_worktrees": 35_000,
    "tests.test_business_memory_runtime": 35_000,
    "tests.test_memory_artifact_reuse": 35_000,
    "tests.test_evaluate_memory_v31": 45_000,
    "tests.test_minutes_budget": 35_000,
    "tests.test_v4_w04_finished_memory": 500_000,
    "tests.test_package_distribution": 450_000,
    "tests.test_merged_meeting_audio": 250_000,
    "tests.test_speaker_profiles": 180_000,
}

_PY_WORKER_CODE = """
import io, json, os, sys, time, unittest
from pathlib import Path
cwd = os.getcwd()
if cwd not in sys.path:
    sys.path.insert(0, cwd)
started = time.monotonic()
stream = io.StringIO()
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
payload = {
    "tests": result.testsRun,
    "failures": len(result.failures),
    "errors": len(result.errors),
    "skipped": len(result.skipped),
    "ok": result.wasSuccessful(),
    "seconds": round(time.monotonic() - started, 3),
    "log": stream.getvalue(),
}
Path(sys.argv[2]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
"""


def parse_shard_spec(spec: str) -> tuple[int, int]:
    parts = spec.strip().split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid shard spec {spec!r}; expected '<i>/<N>' (1-indexed).")
    try:
        index, total = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Invalid shard spec {spec!r}; expected integers '<i>/<N>'.") from exc
    if total < 1 or index < 1 or index > total:
        raise ValueError(f"Invalid shard spec {spec!r}; require 1 <= i <= N and N >= 1.")
    return index, total


def discover_test_modules(repo_root: Path = ROOT) -> list[str]:
    tests_dir = repo_root / "tests"
    return [f"tests.{path.stem}" for path in sorted(tests_dir.glob("test_*.py"))]


def filter_modules_for_platform(modules: Sequence[str], platform: str) -> list[str]:
    if platform == "linux":
        return [mod for mod in modules if mod not in DARWIN_ONLY_SET]
    if platform == "darwin":
        return [mod for mod in modules if mod in DARWIN_ONLY_SET]
    if platform == "all":
        return list(modules)
    raise ValueError(f"Unsupported platform {platform!r}; choose linux, darwin, or all.")


def _module_weight(mod: str, repo_root: Path) -> int:
    stem = mod.removeprefix("tests.")
    test_path = repo_root / "tests" / f"{stem}.py"
    size = test_path.stat().st_size if test_path.is_file() else 0
    return HEAVY_MODULE_WEIGHTS.get(mod, 0) + size


def shard_modules_lpt(
    modules: Sequence[str],
    shard_index: int,
    shard_total: int,
    repo_root: Path = ROOT,
) -> list[str]:
    """Deterministic LPT greedy bin-packing across 1..shard_total."""
    if shard_total == 1:
        return sorted(modules, key=lambda m: (-_module_weight(m, repo_root), m))
    weighted = sorted(
        ((_module_weight(mod, repo_root), mod) for mod in modules),
        key=lambda item: (-item[0], item[1]),
    )
    bins: list[list[str]] = [[] for _ in range(shard_total)]
    loads = [0] * shard_total
    for weight, mod in weighted:
        target = min(range(shard_total), key=lambda idx: (loads[idx], len(bins[idx]), idx))
        bins[target].append(mod)
        loads[target] += weight
    return bins[shard_index - 1]


def _isolated_env(base_env: dict[str, str], state_dir: Path, output_root: Path, *, ci: bool = True) -> dict[str, str]:
    env = dict(base_env)
    for key in ("ZSJH_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_OUTPUT_ROOT"):
        env.pop(key, None)
    env["VERA_WORKBENCH_STATE_DIR"] = str(state_dir)
    env["VERA_WORKBENCH_OUTPUT_ROOT"] = str(output_root)
    if ci:
        env["CI"] = "true"
        env.setdefault("VERA_SKIP_VITEST_SUBPROCESS", "1")
    return env


def run_python_modules(
    modules: Sequence[str],
    *,
    repo_root: Path = ROOT,
    workers: int = 3,
    timeout: int = 240,
    python_exe: str = sys.executable,
    base_env: dict[str, str] | None = None,
    ci: bool = True,
) -> dict[str, object]:
    started = time.monotonic()
    parent_env = dict(os.environ if base_env is None else base_env)

    def run_one(mod: str) -> tuple[str, dict[str, object]]:
        mod_start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="vera-ci-mod-") as tmp_dir:
            tmp_root = Path(tmp_dir).resolve()
            state_dir = tmp_root / "state"
            out_dir = tmp_root / "output"
            result_path = tmp_root / "result.json"
            state_dir.mkdir(mode=0o700)
            out_dir.mkdir(mode=0o700)
            env = _isolated_env(parent_env, state_dir, out_dir, ci=ci)
            try:
                proc = subprocess.run(
                    [python_exe, "-c", _PY_WORKER_CODE, mod, str(result_path)],
                    cwd=repo_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return mod, {
                    "module": mod,
                    "tests": 0,
                    "failures": 0,
                    "errors": 1,
                    "skipped": 0,
                    "ok": False,
                    "seconds": round(time.monotonic() - mod_start, 3),
                    "log": f"TIMEOUT after {timeout}s running {mod}\n",
                }
            if proc.returncode != 0 or not result_path.is_file():
                return mod, {
                    "module": mod,
                    "tests": 0,
                    "failures": 0,
                    "errors": 1,
                    "skipped": 0,
                    "ok": False,
                    "seconds": round(time.monotonic() - mod_start, 3),
                    "log": f"Worker exited with code {proc.returncode}\n{proc.stdout}\n{proc.stderr}\n",
                }
            try:
                data = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return mod, {
                    "module": mod,
                    "tests": 0,
                    "failures": 0,
                    "errors": 1,
                    "skipped": 0,
                    "ok": False,
                    "seconds": round(time.monotonic() - mod_start, 3),
                    "log": f"Malformed worker JSON output:\n{proc.stdout}\n{proc.stderr}\n",
                }
            data["module"] = mod
            return mod, data

    results_by_mod: dict[str, dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(run_one, mod) for mod in modules]
        for fut in as_completed(futures):
            mod, data = fut.result()
            results_by_mod[mod] = data

    ordered = [results_by_mod[mod] for mod in sorted(modules)]
    total_tests = sum(int(item["tests"]) for item in ordered)
    total_failures = sum(int(item["failures"]) for item in ordered)
    total_errors = sum(int(item["errors"]) for item in ordered)
    total_skipped = sum(int(item["skipped"]) for item in ordered)
    failed_modules = [item for item in ordered if not item["ok"]]
    all_ok = (
        not failed_modules
        and total_failures == 0
        and total_errors == 0
        and (not modules or total_tests > total_skipped)
    )
    slowest = sorted(ordered, key=lambda item: -float(item["seconds"]))[:8]
    return {
        "status": "passed" if all_ok else "failed",
        "modules": len(modules),
        "tests": total_tests,
        "failures": total_failures,
        "errors": total_errors,
        "skipped": total_skipped,
        "seconds": round(time.monotonic() - started, 3),
        "slowest": [{"module": item["module"], "seconds": item["seconds"], "tests": item["tests"]} for item in slowest],
        "failed_modules": failed_modules,
        "results": ordered,
    }


def run_js_syntax_checks(repo_root: Path = ROOT) -> list[dict[str, object]]:
    js_scripts = sorted({
        *(repo_root / "static/app").glob("*.js"),
        *(repo_root / "static/app/chunks").glob("*.js"),
    })
    checks: list[dict[str, object]] = []
    for script in js_scripts:
        rel = script.relative_to(repo_root).as_posix()
        name = "javascript_syntax_" + script.relative_to(repo_root / "static/app").as_posix().removesuffix(".js").replace("/", "_")
        started = time.monotonic()
        try:
            proc = subprocess.run(
                ["node", "--check", rel],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            checks.append({
                "name": name,
                "status": "passed" if proc.returncode == 0 else "failed",
                "seconds": round(time.monotonic() - started, 3),
                "output": (proc.stdout + proc.stderr).strip(),
            })
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks.append({
                "name": name,
                "status": "blocked",
                "seconds": round(time.monotonic() - started, 3),
                "reason": type(exc).__name__,
                "output": str(exc),
            })
    return checks


def native_smoke_specs(
    repo_root: Path = ROOT,
    python_exe: str = sys.executable,
    speaker_model_dir: str = "",
) -> tuple[list[tuple[str, list[str]]], list[tuple[str, list[str]]]]:
    """Return (swiftpm_serial_chain, independent_parallel_checks) matching verify_meeting_workbench.py."""
    speaker_engine_cmd = ["/bin/zsh", "native/scripts/test-speaker-local-engine.sh"]
    if speaker_model_dir:
        speaker_engine_cmd.append(speaker_model_dir)
    # Only `test-speaker-local-engine.sh` invokes `swift build --package-path native`;
    # keep SwiftPM steps serialized on one lane while all smoke-cache scripts run in parallel.
    swiftpm_chain = [
        ("native_speaker_local_engine", speaker_engine_cmd),
    ]
    # Content-addressed `smoke-cache` smokes ordered heaviest-first (LPT).
    independent = [
        ("native_capture_finish_recovery", ["/bin/zsh", "native/scripts/test-capture-finish.sh"]),
        ("native_framework_free_smoke", ["/bin/zsh", "native/scripts/smoke.sh"]),
        ("native_speaker_qa_vault_inventory", ["/bin/zsh", "native/scripts/test-speaker-qa-vault.sh", python_exe, str(repo_root)]),
        ("native_cloud_asr_stub", ["/bin/zsh", "native/scripts/test-cloud-asr.sh"]),
        ("native_speaker_archive_range", ["/bin/zsh", "native/scripts/test-speaker-a32-archive.sh", python_exe, str(repo_root)]),
        ("native_speaker_vault_and_feed", ["/bin/zsh", "native/scripts/test-speaker-native.sh"]),
        ("native_speaker_vault_receipts", ["/bin/zsh", "native/scripts/test-speaker-vault-wire.sh", python_exe, str(repo_root)]),
        ("native_speaker_cleanup_only", ["/bin/zsh", "native/scripts/test-speaker-cleanup-only.sh", python_exe, str(repo_root)]),
        ("native_speaker_r5_parallel_offline", [python_exe, "native/scripts/test-speaker-r5-parallel-offline.py"]),
        ("native_update_install", ["/bin/zsh", "native/scripts/test-update-install.sh"]),
        ("native_speaker_live_selection", ["/bin/zsh", "native/scripts/test-speaker-live-selection.sh"]),
        ("native_speaker_matcher", ["/bin/zsh", "native/scripts/test-speaker-matcher.sh"]),
        ("native_realtime_asr_enhancement", ["/bin/zsh", "native/scripts/test-realtime-asr.sh"]),
        ("native_speech_local_only_stop", ["/bin/zsh", "native/scripts/test-speech-local-only-stop.sh"]),
        ("native_release_check", ["/bin/zsh", "native/scripts/test-release-check.sh"]),
    ]
    return swiftpm_chain, independent


def _default_native_exec(
    name: str,
    command: Sequence[str],
    repo_root: Path,
    timeout: int,
    base_env: dict[str, str],
) -> dict[str, object]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"vera-ci-{name}-") as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()
        state_dir = tmp_root / "state"
        out_dir = tmp_root / "output"
        state_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        env = _isolated_env(base_env, state_dir, out_dir)
        try:
            proc = subprocess.run(
                list(command),
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "name": name,
                "status": "passed" if proc.returncode == 0 else "failed",
                "returncode": proc.returncode,
                "seconds": round(time.monotonic() - started, 3),
                "output": proc.stdout + proc.stderr,
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "name": name,
                "status": "blocked",
                "reason": type(exc).__name__,
                "seconds": round(time.monotonic() - started, 3),
                "output": f"{type(exc).__name__}: {exc}\n",
            }


def _prewarm_smoke_cache(repo_root: Path, timeout: int, base_env: dict[str, str]) -> dict[str, object] | None:
    """Compile shared AudioCore dylib and DesktopHost support objects once before fanning out."""
    cache_script = repo_root / "native/scripts/_smoke_cache.sh"
    if not cache_script.is_file():
        return None
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["/bin/zsh", str(cache_script), "--prewarm"],
            cwd=repo_root,
            env=base_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return None
        return {
            "name": "native_smoke_cache_prewarm",
            "status": "failed",
            "returncode": proc.returncode,
            "seconds": round(time.monotonic() - started, 3),
            "output": proc.stdout + proc.stderr,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "name": "native_smoke_cache_prewarm",
            "status": "blocked",
            "reason": type(exc).__name__,
            "seconds": round(time.monotonic() - started, 3),
            "output": f"{type(exc).__name__}: {exc}\n",
        }


def run_native_smokes(
    *,
    repo_root: Path = ROOT,
    jobs: int = 2,
    timeout: int = 240,
    python_exe: str = sys.executable,
    speaker_model_dir: str = "",
    require_speaker_models: bool = False,
    output_dir: Path | None = None,
    runner: Callable[[str, Sequence[str], Path, int, dict[str, str]], dict[str, object]] = _default_native_exec,
) -> dict[str, object]:
    started = time.monotonic()
    # With the strict gate enabled the second invocation owns the actual model run.
    swiftpm_chain, independent = native_smoke_specs(
        repo_root, python_exe, "" if require_speaker_models else speaker_model_dir,
    )
    if require_speaker_models:
        swiftpm_chain.append(("native_speaker_real_coreml_required", [
            "/bin/zsh", "native/scripts/test-speaker-local-engine.sh",
            speaker_model_dir or "__MISSING_REQUIRED_MODEL_DIR__", "--require-models",
        ]))
    base_env = dict(os.environ)
    base_env.setdefault("ZSJH_PYTHON", python_exe)

    if runner is _default_native_exec:
        prewarm_err = _prewarm_smoke_cache(repo_root, timeout, base_env)
        if prewarm_err is not None:
            if output_dir is not None:
                output_dir.mkdir(parents=True, exist_ok=True)
                (output_dir / "native_smoke_cache_prewarm.log").write_text(
                    str(prewarm_err.get("output", "")), encoding="utf-8"
                )
            return {
                "status": "failed",
                "jobs": max(1, jobs),
                "timeout": timeout,
                "seconds": round(time.monotonic() - started, 3),
                "checks": [{k: v for k, v in prewarm_err.items() if k != "output"}],
                "failed_checks": [prewarm_err],
            }

    def run_chain(chain: Sequence[tuple[str, list[str]]]) -> list[dict[str, object]]:
        out = []
        for name, cmd in chain:
            out.append(runner(name, cmd, repo_root, timeout, base_env))
        return out

    results_by_name: dict[str, dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        chain_future = pool.submit(run_chain, swiftpm_chain)
        ind_futures = [pool.submit(runner, name, cmd, repo_root, timeout, base_env) for name, cmd in independent]
        for entry in chain_future.result():
            results_by_name[str(entry["name"])] = entry
        for fut in as_completed(ind_futures):
            entry = fut.result()
            results_by_name[str(entry["name"])] = entry

    expected_order = [name for name, _ in swiftpm_chain] + [name for name, _ in independent]
    ordered = [results_by_name[name] for name in expected_order]
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        for entry in ordered:
            (output_dir / f"{entry['name']}.log").write_text(str(entry.get("output", "")), encoding="utf-8")

    passed = all(entry["status"] == "passed" for entry in ordered)
    return {
        "status": "passed" if passed else "failed",
        "jobs": max(1, jobs),
        "timeout": timeout,
        "seconds": round(time.monotonic() - started, 3),
        "checks": [
            {k: v for k, v in entry.items() if k != "output"}
            for entry in ordered
        ],
        "failed_checks": [entry for entry in ordered if entry["status"] != "passed"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--platform", choices=("linux", "darwin", "all"), default=None)
    parser.add_argument("--shard", default="1/1", help="1-indexed shard spec '<i>/<N>'.")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--js-syntax", action="store_true")
    parser.add_argument("--native-smokes", action="store_true")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--speaker-model-dir", default=os.environ.get("VERA_SPEAKER_MODEL_DIR", ""))
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--list-only", action="store_true")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    if not args.platform and not args.native_smokes and not args.js_syntax:
        parser.error("Specify at least one of --platform, --js-syntax, or --native-smokes.")

    report: dict[str, object] = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "python": sys.version.split()[0]}
    overall_ok = True

    if args.platform:
        shard_idx, shard_total = parse_shard_spec(args.shard)
        all_mods = discover_test_modules(repo_root)
        plat_mods = filter_modules_for_platform(all_mods, args.platform)
        selected = shard_modules_lpt(plat_mods, shard_idx, shard_total, repo_root)
        if args.list_only:
            print(json.dumps({
                "platform": args.platform,
                "shard": f"{shard_idx}/{shard_total}",
                "total_discovered": len(all_mods),
                "platform_modules": len(plat_mods),
                "selected_count": len(selected),
                "modules": selected,
            }, ensure_ascii=False, indent=2))
            return 0
        py_res = run_python_modules(
            selected,
            repo_root=repo_root,
            workers=args.workers,
            timeout=args.timeout,
        )
        if args.output is not None:
            args.output.mkdir(parents=True, exist_ok=True)
            log_text = "\n".join(f"=== {r['module']} ({r['seconds']}s) ===\n{r['log']}" for r in py_res["results"])
            (args.output / "python-shard.log").write_text(log_text, encoding="utf-8")
        if py_res["status"] != "passed":
            overall_ok = False
            for failed in py_res["failed_modules"]:
                print(f"\n--- FAILED MODULE: {failed['module']} ({failed['seconds']}s) ---", file=sys.stderr)
                print(str(failed["log"])[-12000:], file=sys.stderr)
        report["python_shard"] = {
            "platform": args.platform,
            "shard": f"{shard_idx}/{shard_total}",
            "status": py_res["status"],
            "modules": py_res["modules"],
            "tests": py_res["tests"],
            "failures": py_res["failures"],
            "errors": py_res["errors"],
            "skipped": py_res["skipped"],
            "seconds": py_res["seconds"],
            "slowest": py_res["slowest"],
        }

    if args.js_syntax:
        js_checks = run_js_syntax_checks(repo_root)
        js_ok = all(c["status"] == "passed" for c in js_checks) and len(js_checks) > 0
        if not js_ok:
            overall_ok = False
            for failed in js_checks:
                if failed["status"] != "passed":
                    print(f"\n--- FAILED JS SYNTAX: {failed['name']} ---\n{failed.get('output', '')}", file=sys.stderr)
        report["js_syntax"] = {
            "status": "passed" if js_ok else "failed",
            "files": len(js_checks),
            "checks": js_checks,
        }

    if args.native_smokes:
        nat_res = run_native_smokes(
            repo_root=repo_root,
            jobs=args.jobs,
            timeout=args.timeout,
            speaker_model_dir=args.speaker_model_dir,
            output_dir=args.output,
        )
        if nat_res["status"] != "passed":
            overall_ok = False
            for failed in nat_res["failed_checks"]:
                print(f"\n--- FAILED NATIVE SMOKE: {failed['name']} ({failed['seconds']}s) ---", file=sys.stderr)
                print(str(failed.get("output", ""))[-12000:], file=sys.stderr)
        report["native_smokes"] = {
            "status": nat_res["status"],
            "jobs": nat_res["jobs"],
            "timeout": nat_res["timeout"],
            "seconds": nat_res["seconds"],
            "checks": nat_res["checks"],
        }

    report["status"] = "passed" if overall_ok else "failed"
    if args.output is not None:
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
