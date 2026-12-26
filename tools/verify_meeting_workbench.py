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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--require-speaker-models", action="store_true")
    parser.add_argument("--speaker-model-dir", default=os.environ.get("VERA_SPEAKER_MODEL_DIR", ""))
    parser.add_argument("--output", type=Path, default=ROOT / ".zsjh/workbench-verification")
    args = parser.parse_args()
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
        stream = io.StringIO()
        # The repository now contains only workbench tests. Discovery includes new
        # regressions automatically, rather than silently omitting new test files.
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
        started = time.monotonic()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
        (output / "workbench-unittest.log").write_text(stream.getvalue(), encoding="utf-8")
        suite_passed = result.wasSuccessful() and result.testsRun > len(result.skipped)
        checks.append({"name": "workbench_contracts_and_lifecycle", "status": "passed" if suite_passed else "failed",
                       "tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
                       "skipped": len(result.skipped),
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
        for name, command in commands:
            try:
                # The first native smoke compiles the Swift package on a cold runner.
                timeout = 240 if name in {"native_framework_free_smoke", "native_speaker_local_engine", "native_speaker_real_coreml_required", "native_capture_finish_recovery"} else 60
                value = subprocess.run(command, cwd=ROOT, env=child_env, capture_output=True, text=True, timeout=timeout)
                (output / (name + ".log")).write_text(value.stdout + value.stderr, encoding="utf-8")
                checks.append({"name": name, "status": "passed" if value.returncode == 0 else "failed", "evidence": name + ".log"})
            except (OSError, subprocess.TimeoutExpired) as exc:
                checks.append({"name": name, "status": "blocked", "reason": type(exc).__name__})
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
