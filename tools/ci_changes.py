"""Zero-API-quota git-diff path classifier for GitHub Actions CI routing.

Determines which verification scopes (`frontend`, `python`, `native`, `darwin_python`)
need to run for a change set. Fails open (enables all scopes) on unknown paths,
CI/dependency edits, git errors, or `--full` (used on `push: main` and manual runs).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ci_test_shard import DARWIN_ONLY_MODULES

SCOPES = ("frontend", "python", "native", "darwin_python")

FULL_TRIGGER_EXACT = frozenset({
    "requirements-workbench.txt",
    "requirements-build.txt",
    "requirements-build.lock",
    "tools/ci_changes.py",
    "tools/ci_test_shard.py",
    "tools/verify_meeting_workbench.py",
})

FULL_TRIGGER_PREFIXES = (
    ".github/",
)

IGNORED_EXACT = frozenset({
    "LICENSE",
    ".gitignore",
    ".gitattributes",
    ".graphifyignore",
    ".env.live.example",
})

IGNORED_PREFIXES = (
    "docs/",
)

# Single source of truth derived directly from tools.ci_test_shard.DARWIN_ONLY_MODULES.
DARWIN_PYTHON_TEST_PATHS = frozenset(
    f"{module.replace('.', '/')}.py" for module in DARWIN_ONLY_MODULES
)

# Top-level cross-platform Python entrypoints outside live/ that run on Linux.
PYTHON_ROOT_FILES = frozenset({
    "live_api.py",
})

# Production / tooling files exercised exclusively or critically by Darwin-only Python tests.
DARWIN_PYTHON_TRIGGER_EXACT = frozenset({
    "live/audio_bridge.py",
    "live/local_files.py",
    "live/meeting_archive.py",
    "live/meeting_storage.py",
    "live/minutes_restore.py",
    "live/obsidian_audio.py",
    "live/obsidian_files.py",
    "live/obsidian_relations.py",
    "live/obsidian_vault.py",
    "live/recording_archive.py",
    "live/workbench_audio_codec.py",
    "live/workbench_cli.py",
    "tools/release_privacy.py",
})

DARWIN_PYTHON_TRIGGER_PREFIXES = (
    "live/speaker_",
)

NATIVE_COUPLED_TOOLS = frozenset({
    "tools/build_speaker_qa_app.py",
    "tools/build_fingerprint.py",
    "tools/build_workbench_backend.sh",
    "tools/speaker_qa_fixture.py",
    "tools/test_build_speaker_qa_app.py",
})

# These files are read or loaded by Linux contract tests outside normal Python imports.
NATIVE_PYTHON_CONTRACT_FILES = frozenset({
    "native/Sources/DesktopHost/DesktopHost.swift",
    "native/scripts/sign-distribution.py",
    "native/scripts/publish-release.py",
    "native/scripts/probe_desktop_backend.py",
    "native/DesktopInfo.plist",
})


def _normalize(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _is_ignored(path: str) -> bool:
    if path in IGNORED_EXACT:
        return True
    if path.startswith("LICENSE.") or path.endswith(".md"):
        return True
    return any(path.startswith(prefix) for prefix in IGNORED_PREFIXES)


def _all_true(reason: str, changed_count: int = 0, unknown_paths: Sequence[str] = ()) -> dict[str, object]:
    return {
        "frontend": True,
        "python": True,
        "native": True,
        "darwin_python": True,
        "reason": reason,
        "changed_count": changed_count,
        "unknown_paths": list(unknown_paths),
    }


def classify_paths(paths: Sequence[str], *, force_full: bool = False) -> dict[str, object]:
    normalized = [_normalize(p) for p in paths if p and p.strip()]
    if force_full:
        return _all_true("forced_full", changed_count=len(normalized))
    if not normalized:
        return {
            "frontend": False,
            "python": False,
            "native": False,
            "darwin_python": False,
            "reason": "no_changes",
            "changed_count": 0,
            "unknown_paths": [],
        }

    for path in normalized:
        if path in FULL_TRIGGER_EXACT or any(path.startswith(prefix) for prefix in FULL_TRIGGER_PREFIXES):
            return _all_true("ci_or_dependency_change", changed_count=len(normalized))

    scopes = {name: False for name in SCOPES}
    unknown: list[str] = []

    for path in normalized:
        matched = False

        if _is_ignored(path):
            continue

        if path.startswith("frontend/") or path.startswith("static/"):
            # Frontend and static bundle edits also trigger Linux Python contract tests
            # (e.g. test_workbench_frontend_contract.py) while still skipping macOS.
            scopes["frontend"] = True
            scopes["python"] = True
            matched = True

        if path.startswith("native/"):
            scopes["native"] = True
            scopes["darwin_python"] = True
            if path in NATIVE_PYTHON_CONTRACT_FILES:
                scopes["python"] = True
            matched = True

        if path in NATIVE_COUPLED_TOOLS:
            scopes["native"] = True
            scopes["darwin_python"] = True
            scopes["python"] = True
            matched = True

        if path in DARWIN_PYTHON_TEST_PATHS:
            scopes["darwin_python"] = True
            matched = True
        elif path.startswith("tests/"):
            scopes["python"] = True
            matched = True

        if path in DARWIN_PYTHON_TRIGGER_EXACT or any(
            path.startswith(prefix) for prefix in DARWIN_PYTHON_TRIGGER_PREFIXES
        ):
            scopes["python"] = True
            scopes["darwin_python"] = True
            matched = True
        elif (
            path in PYTHON_ROOT_FILES
            or path.startswith("live/")
            or path.startswith("tools/")
            or path.startswith("templates/")
            or path.startswith("third_party/")
        ):
            scopes["python"] = True
            matched = True

        if not matched:
            unknown.append(path)

    if unknown:
        return _all_true("unknown_paths_fail_open", changed_count=len(normalized), unknown_paths=unknown)

    active = [name for name in SCOPES if scopes[name]]
    reason = "scoped:" + ",".join(active) if active else "docs_or_metadata_only"
    return {
        **scopes,
        "reason": reason,
        "changed_count": len(normalized),
        "unknown_paths": [],
    }


def git_changed_paths(repo_root: Path, base: str, head: str) -> tuple[bool, list[str], str]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, head],
            cwd=repo_root,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, [], f"git_diff_exception:{type(exc).__name__}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return False, [], f"git_diff_rc_{proc.returncode}:{err[:160]}"
    raw = proc.stdout.decode("utf-8", errors="surrogateescape")
    paths = [entry for entry in raw.split("\0") if entry]
    return True, paths, ""


def write_github_output(output_path: Path, decision: dict[str, object]) -> None:
    lines = [f"{name}={'true' if decision[name] else 'false'}" for name in SCOPES]
    lines.append(f"reason={decision['reason']}")
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--base", default="HEAD^1")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--full", action="store_true", help="Force all verification scopes to true.")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.full:
        decision = classify_paths([], force_full=True)
    else:
        ok, paths, err = git_changed_paths(args.repo_root.resolve(), args.base, args.head)
        if not ok:
            decision = _all_true(f"git_diff_fail_open:{err}")
        else:
            decision = classify_paths(paths, force_full=False)

    if args.github_output is not None:
        write_github_output(args.github_output, decision)

    print(json.dumps(decision, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
