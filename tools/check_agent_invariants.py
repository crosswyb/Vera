#!/usr/bin/env python3
"""AST-based mechanical enforcement of Vera test & CI invariants.

Replaces prose guardrails with fast deterministic checks (privacy/home-path scanning
is owned by tools/release_privacy.py to keep a single source of truth):
1. Python tests must use tests.loopback_http (or explicitly override server_bind) instead of bare
   http.server.HTTPServer / ThreadingHTTPServer (avoids macOS reverse-DNS stalls & 0.5s polls).
2. Native smoke scripts compiling AudioCore/SpeakerVault must source native/scripts/_smoke_cache.sh.
3. tools/ci_changes.py must import DARWIN_ONLY_MODULES from tools.ci_test_shard (single source).
"""

from __future__ import annotations

import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BARE_HTTP_SERVERS = {"HTTPServer", "ThreadingHTTPServer"}


def _attr_leaf(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def check_python_tests(root: pathlib.Path) -> list[str]:
    violations: list[str] = []
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return violations

    for py_file in sorted(tests_dir.rglob("*.py")):
        if py_file.name in {"loopback_http.py", "test_agent_invariants.py"}:
            continue
        rel = py_file.relative_to(root).as_posix()
        src = py_file.read_text(encoding="utf-8", errors="ignore")

        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            violations.append(f"{rel}:{exc.lineno}: SyntaxError while auditing invariants: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                base_names = {_attr_leaf(b) for b in node.bases}
                if base_names & BARE_HTTP_SERVERS:
                    defines_bind = any(
                        isinstance(item, ast.FunctionDef) and item.name == "server_bind"
                        for item in node.body
                    )
                    if not defines_bind:
                        violations.append(
                            f"{rel}:{node.lineno}: class {node.name} inherits bare {sorted(base_names & BARE_HTTP_SERVERS)}; "
                            "inherit tests.loopback_http.LoopbackThreadingHTTPServer/LoopbackHTTPServer instead"
                        )
            elif isinstance(node, ast.Call):
                leaf = _attr_leaf(node.func)
                if leaf in BARE_HTTP_SERVERS:
                    violations.append(
                        f"{rel}:{node.lineno}: bare {leaf}(...) call; use tests.loopback_http instead"
                    )
    return violations


def check_native_smoke_cache(root: pathlib.Path) -> list[str]:
    violations: list[str] = []
    scripts_dir = root / "native" / "scripts"
    if not scripts_dir.is_dir():
        return violations
    for sh in sorted(scripts_dir.glob("test-*.sh")):
        src = sh.read_text(encoding="utf-8", errors="ignore")
        if ("AudioCore" in src or "SpeakerVault" in src) and "swiftc" in src and "_smoke_cache.sh" not in src:
            violations.append(f"{sh.relative_to(root).as_posix()}: invokes swiftc without sourcing _smoke_cache.sh")
    return violations


def check_ci_darwin_single_source(root: pathlib.Path) -> list[str]:
    ci_changes = root / "tools" / "ci_changes.py"
    if not ci_changes.is_file():
        return []
    src = ci_changes.read_text(encoding="utf-8", errors="ignore")
    if "DARWIN_ONLY_MODULES" in src and "ci_test_shard" not in src:
        return ["tools/ci_changes.py: defines DARWIN_ONLY_MODULES without importing from tools.ci_test_shard"]
    return []


def run_all(root: pathlib.Path = ROOT) -> list[str]:
    return (
        check_python_tests(root)
        + check_native_smoke_cache(root)
        + check_ci_darwin_single_source(root)
    )


def main() -> int:
    violations = run_all(ROOT)
    if violations:
        print(f"FAIL: {len(violations)} agent invariant violation(s) found:")
        for v in violations:
            print(f"  - {v}")
        return 1
    print("OK: all Vera mechanical agent invariants passed (0 violations).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
