#!/usr/bin/env python3
"""Fast targeted and parallel Python test runner for Vera edit-verify loops.

Maps changed files (from git working tree or --files) to affected tests/test_*.py
modules via a static AST import graph, runs selected modules in parallel with
isolated temporary VERA_WORKBENCH_STATE_DIR / VERA_WORKBENCH_OUTPUT_ROOT
directories, and skips the slow Vitest subprocess unless frontend/ changed or
--with-vitest is explicitly passed.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
import contextlib
from dataclasses import dataclass
import hashlib
import importlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

_SKIP_DIRS = frozenset({
    ".git",
    ".venv",
    ".venv-live",
    "node_modules",
    "__pycache__",
    ".build",
    "build",
    "dist",
    "native",
    "frontend",
    "static",
    "templates",
    "docs",
    "outputs",
    "third_party",
    "graphify-out",
    ".zsjh",
    ".ruff_cache",
})

# Modules known to take longer start first under longest-processing-time (LPT)
# scheduling so parallel runs finish without tail stragglers.
_PRIORITY_TESTS = (
    "tests/test_workbench_frontend_contract.py",
    "tests/test_v4_w04_finished_memory.py",
    "tests/test_memory_learning_quality_runtime.py",
    "tests/test_workbench_ask_session.py",
    "tests/test_memory_learning_quality_product_replay.py",
    "tests/test_business_memory_runtime.py",
    "tests/test_clean_worktrees.py",
)

# Fan-out / fan-in thresholds separating application-wide wiring facades
# (such as Flask app assembly or shared DB core) from feature domain modules.
_HUB_OUT_DEGREE = 12
_HUB_IN_DEGREE = 25

_CACHE_VERSION = 1

_IMPORT_BYTES_RE = re.compile(
    rb"^[ \t]*(?:import[ \t]+[^\r\n#]+|"
    rb"from[ \t]+\.*[\w.]*[ \t]+import[ \t]+"
    rb"(?:\([^)]*\)|[^\r\n#]+(?:\\\r?\n[^\r\n#]+)*))",
    re.MULTILINE,
)

_FRONTEND_CONTRACT_TEST = "tests/test_workbench_frontend_contract.py"
_RELEASE_PRIVACY_TEST = "tests/test_release_privacy.py"

# importlib loaders, shell invocations and metadata reads have no Python import edges.
_FILE_CONTRACTS = {
    "native/DesktopInfo.plist": ("release_build",),
    "native/scripts/sign-distribution.py": ("sign_distribution_parallel",),
    "native/scripts/publish-release.py": ("release_publish", "release_publish_perf"),
    "native/scripts/probe_desktop_backend.py": ("release_publish_perf",),
    "native/scripts/package-distribution.sh": ("package_distribution",),
    "native/scripts/build-app.sh": ("build_fingerprint",),
    "native/scripts/build-desktop.sh": ("build_fingerprint",),
    "native/scripts/build-icon.sh": ("build_fingerprint",),
    "native/scripts/build-qwen-asr.sh": ("build_fingerprint",),
    "tools/build_workbench_backend.sh": ("build_fingerprint",),
    "tools/build_speaker_qa_app.py": ("speaker_qa_packaging",),
    "tools/test_build_speaker_qa_app.py": ("speaker_qa_packaging",),
}


@dataclass
class ImportGraph:
    path_to_mod: dict[str, str]
    mod_to_path: dict[str, str]
    fwd: dict[str, set[str]]
    rev: dict[str, set[str]]
    all_tests: list[str]
    graph_ms: float


def _rel_path_to_module(rel_posix: str) -> str:
    if rel_posix.endswith("/__init__.py"):
        return rel_posix[:-12].replace("/", ".")
    if rel_posix == "__init__.py":
        return ""
    return rel_posix[:-3].replace("/", ".")


def _discover_python_files(root: Path) -> list[tuple[str, Path, int, int]]:
    discovered: list[tuple[str, Path, int, int]] = []
    root_str = str(root)
    prefix_len = len(root_str) + 1
    stack = [root_str]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name not in _SKIP_DIRS and not name.startswith("."):
                            stack.append(entry.path)
                    elif name.endswith(".py") and entry.is_file(follow_symlinks=False):
                        stat_info = entry.stat(follow_symlinks=False)
                        rel = entry.path[prefix_len:].replace(os.sep, "/")
                        discovered.append((rel, Path(entry.path), stat_info.st_mtime_ns, stat_info.st_size))
        except OSError:
            continue
    discovered.sort(key=lambda item: item[0])
    return discovered


def _iter_import_nodes(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    nodes: list[ast.Import | ast.ImportFrom] = []
    stack: list[ast.AST] = list(getattr(tree, "body", ()))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            nodes.append(node)
            continue
        for attr in ("body", "orelse", "finalbody"):
            children = getattr(node, attr, None)
            if isinstance(children, list):
                stack.extend(children)
        handlers = getattr(node, "handlers", None)
        if isinstance(handlers, list):
            for handler in handlers:
                stack.extend(handler.body)
        cases = getattr(node, "cases", None)
        if isinstance(cases, list):
            for case in cases:
                stack.extend(case.body)
    return nodes


def _extract_raw_imports(raw: bytes) -> list[list[Any]]:
    """Extract static import specs via AST from Python source bytes.

    Slices import statements before feeding them to ast.parse for <50ms cold
    graph construction; falls back to full ast.parse on edge-case syntax.
    """
    chunks = [match.group(0).lstrip().decode("utf-8", "ignore") for match in _IMPORT_BYTES_RE.finditer(raw)]
    if not chunks:
        return []
    nodes: list[ast.Import | ast.ImportFrom]
    try:
        tree = ast.parse("\n".join(chunks))
        nodes = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    except SyntaxError:
        nodes = []
        need_full = False
        for chunk in chunks:
            try:
                sub = ast.parse(chunk)
                nodes.extend(node for node in sub.body if isinstance(node, (ast.Import, ast.ImportFrom)))
            except SyntaxError:
                if "(" in chunk and chunk.startswith("from"):
                    need_full = True
                    break
        if need_full:
            try:
                nodes = _iter_import_nodes(ast.parse(raw.decode("utf-8", "ignore")))
            except SyntaxError:
                nodes = []

    specs: list[list[Any]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            specs.append(["I", None, 0, [alias.name for alias in node.names]])
        else:
            specs.append(["F", node.module or "", node.level, [alias.name for alias in node.names]])
    return specs


def _cache_file_for(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"vera-quick-check-ast-{digest}.json"


def _load_ast_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != _CACHE_VERSION:
        return {}
    files = payload.get("files")
    return files if isinstance(files, dict) else {}


def _save_ast_cache(cache_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    payload = json.dumps({"version": _CACHE_VERSION, "files": entries}, separators=(",", ":"))
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".vera-qc-cache-", dir=str(cache_path.parent))
        tmp_path = Path(tmp_name)
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, cache_path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def build_import_graph(root: Path, *, use_cache: bool = True) -> ImportGraph:
    started = time.perf_counter()
    root_real = root.resolve()
    py_files = _discover_python_files(root_real)

    path_to_mod: dict[str, str] = {}
    mod_to_path: dict[str, str] = {}
    sibling_by_dir: dict[str, dict[str, str]] = defaultdict(dict)
    for rel, _, _, _ in py_files:
        mod = _rel_path_to_module(rel)
        if not mod:
            continue
        path_to_mod[rel] = mod
        mod_to_path[mod] = rel
        parent_dir = rel.rpartition("/")[0]
        if parent_dir:
            sibling_by_dir[parent_dir][Path(rel).stem] = mod

    cache_path = _cache_file_for(root_real) if use_cache else None
    cached_files = _load_ast_cache(cache_path) if cache_path is not None else {}
    updated_cache: dict[str, dict[str, Any]] = {}
    cache_dirty = False

    parsed_specs: list[tuple[str, list[list[Any]]]] = []
    for rel, abs_path, mtime_ns, size in py_files:
        if rel not in path_to_mod:
            continue
        cached = cached_files.get(rel)
        if (
            cached is not None
            and cached.get("mtime_ns") == mtime_ns
            and cached.get("size") == size
            and isinstance(cached.get("imports"), list)
        ):
            specs = cached["imports"]
        else:
            try:
                raw = abs_path.read_bytes()
            except OSError:
                specs = []
            else:
                specs = _extract_raw_imports(raw)
            cache_dirty = True
        updated_cache[rel] = {"mtime_ns": mtime_ns, "size": size, "imports": specs}
        parsed_specs.append((rel, specs))

    if cache_path is not None and (cache_dirty or len(updated_cache) != len(cached_files)):
        _save_ast_cache(cache_path, updated_cache)

    fwd: dict[str, set[str]] = defaultdict(set)
    rev: dict[str, set[str]] = defaultdict(set)

    for rel, specs in parsed_specs:
        mod = path_to_mod[rel]
        pkg = mod if rel.endswith("/__init__.py") else mod.rpartition(".")[0]
        parent_dir = rel.rpartition("/")[0]
        siblings = sibling_by_dir.get(parent_dir, {})

        def _link(target_mod: str) -> None:
            if target_mod and target_mod != mod and target_mod in mod_to_path:
                fwd[mod].add(target_mod)
                rev[target_mod].add(mod)

        for kind, module_name, level, names in specs:
            if kind == "I":
                for name in names:
                    cur = name
                    matched = False
                    while cur:
                        if cur in mod_to_path:
                            _link(cur)
                            matched = True
                            break
                        cur = cur.rpartition(".")[0]
                    if not matched and "." not in name and name in siblings:
                        _link(siblings[name])
            else:
                base = module_name or ""
                if level > 0:
                    parts = pkg.split(".") if pkg else []
                    up = level - 1
                    if up <= len(parts):
                        prefix = ".".join(parts[: len(parts) - up])
                        base = f"{prefix}.{base}" if (prefix and base) else (prefix or base)
                    else:
                        base = ""
                if base in mod_to_path:
                    _link(base)
                elif level == 0 and "." not in base and base in siblings:
                    _link(siblings[base])
                for name in names:
                    cand = f"{base}.{name}" if base else name
                    if cand in mod_to_path:
                        _link(cand)

    all_tests = sorted(
        rel for rel in path_to_mod if rel.startswith("tests/test_") and rel.endswith(".py")
    )
    graph_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return ImportGraph(
        path_to_mod=path_to_mod,
        mod_to_path=mod_to_path,
        fwd=dict(fwd),
        rev=dict(rev),
        all_tests=all_tests,
        graph_ms=graph_ms,
    )


def _normalize_changed_files(root: Path, files: list[str]) -> list[str]:
    root_real = root.resolve()
    normalized: list[str] = []
    seen: set[str] = set()
    for item in files:
        raw = item.strip()
        if not raw:
            continue
        path = Path(raw)
        if path.is_absolute():
            try:
                rel = path.resolve().relative_to(root_real).as_posix()
            except ValueError:
                continue
        else:
            rel = raw.replace("\\", "/").removeprefix("./")
        if rel and rel not in seen:
            seen.add(rel)
            normalized.append(rel)
    return sorted(normalized)


def detect_changed_files(root: Path, *, base_ref: str | None = None) -> list[str]:
    root_real = root.resolve()
    changed: set[str] = set()

    status = subprocess.run(
        ["git", "-C", str(root_real), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        check=False,
    )
    if status.returncode != 0:
        raise RuntimeError(status.stderr.decode("utf-8", "replace").strip() or "git status failed")

    tokens = status.stdout.split(b"\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        code = entry[:2].decode("ascii", "replace")
        path_bytes = entry[3:]
        path_str = path_bytes.decode("utf-8", "surrogateescape")
        if path_str:
            changed.add(path_str)
        # Renamed/copied porcelain entries have a second NUL-terminated original path.
        if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
            idx += 1

    if base_ref:
        diff = subprocess.run(
            ["git", "-C", str(root_real), "diff", "--name-only", "-z", f"{base_ref}...HEAD"],
            capture_output=True,
            check=False,
        )
        if diff.returncode != 0:
            raise RuntimeError(diff.stderr.decode("utf-8", "replace").strip() or f"git diff {base_ref}...HEAD failed")
        for raw_path in diff.stdout.split(b"\0"):
            if raw_path:
                changed.add(raw_path.decode("utf-8", "surrogateescape"))

    return _normalize_changed_files(root_real, sorted(changed))


def should_skip_vitest(changed_files: list[str], *, with_vitest: bool = False) -> bool:
    if with_vitest:
        return False
    return not any(path == "frontend" or path.startswith("frontend/") for path in changed_files)


def _detect_hubs(graph: ImportGraph) -> set[str]:
    hubs = {
        mod
        for mod, rel in graph.mod_to_path.items()
        if not rel.startswith("tests/")
        and (
            len(graph.fwd.get(mod, ())) >= _HUB_OUT_DEGREE
            or len(graph.rev.get(mod, ())) >= _HUB_IN_DEGREE
        )
    }
    for mod, rel in graph.mod_to_path.items():
        if not rel.startswith("tests/"):
            dependents = graph.rev.get(mod, ())
            if dependents and all(dep in hubs for dep in dependents):
                hubs.add(mod)
    return hubs


def resolve_affected_tests(
    root: Path,
    changed_files: list[str],
    *,
    transitive: bool = False,
    use_cache: bool = True,
) -> tuple[list[str], float]:
    root_real = root.resolve()
    normalized = _normalize_changed_files(root_real, changed_files)
    graph = build_import_graph(root_real, use_cache=use_cache)
    if not normalized:
        return [], graph.graph_ms

    hubs = set() if transitive else _detect_hubs(graph)
    all_tests_set = set(graph.all_tests)
    selected: set[str] = set()
    starts: set[str] = set()
    queue: deque[str] = deque()
    visited: set[str] = set()

    for rel in normalized:
        for contract in _FILE_CONTRACTS.get(rel, ()):
            selected.add(f"tests/test_{contract}.py")
        if rel in all_tests_set:
            selected.add(rel)

        mod = graph.path_to_mod.get(rel)
        if mod:
            starts.add(mod)
            if mod not in visited:
                visited.add(mod)
                queue.append(mod)
            if not rel.startswith("tests/"):
                stem = Path(rel).stem
                if len(stem) >= 4 and stem != "__init__":
                    stem_pat = re.compile(rf"(?:^|_){re.escape(stem)}(?:_|$)")
                    for test_rel in graph.all_tests:
                        if stem_pat.search(Path(test_rel).stem):
                            selected.add(test_rel)
            continue

        # Non-Python files with explicit Python contract tests.
        if (
            rel == "frontend"
            or rel.startswith("frontend/")
            or rel == "templates/workbench.html"
            or rel.startswith("static/app/")
            or rel == "native/Sources/DesktopHost/DesktopHost.swift"
        ):
            if _FRONTEND_CONTRACT_TEST in all_tests_set:
                selected.add(_FRONTEND_CONTRACT_TEST)
        elif rel == ".github/workflows/release-privacy.yml":
            if _RELEASE_PRIVACY_TEST in all_tests_set:
                selected.add(_RELEASE_PRIVACY_TEST)
        elif rel.startswith("tests/fixtures/"):
            needle = Path(rel).name.encode("utf-8")
            for test_rel in graph.all_tests:
                try:
                    if needle in (root_real / test_rel).read_bytes():
                        selected.add(test_rel)
                except OSError:
                    continue

    while queue:
        current = queue.popleft()
        if current not in starts and current in hubs:
            continue
        for dependent in graph.rev.get(current, ()):
            dep_rel = graph.mod_to_path[dependent]
            if dep_rel in all_tests_set:
                selected.add(dep_rel)
            elif dependent not in visited:
                visited.add(dependent)
                queue.append(dependent)

    existing = sorted(rel for rel in selected if (root_real / rel).is_file())
    return existing, graph.graph_ms


def discover_all_tests(root: Path) -> list[str]:
    root_real = root.resolve()
    tests_dir = root_real / "tests"
    if not tests_dir.is_dir():
        return []
    return sorted(
        f"tests/{path.name}"
        for path in tests_dir.glob("test_*.py")
        if path.is_file()
    )


def resolve_worker_count(workers: int, num_tests: int) -> int:
    if num_tests <= 1:
        return 1
    if workers > 0:
        return min(workers, num_tests)
    auto = max(1, min(6, os.cpu_count() or 1))
    return min(auto, num_tests)


def _schedule_lpt(root: Path, test_files: list[str]) -> list[str]:
    priority_rank = {path: idx for idx, path in enumerate(_PRIORITY_TESTS)}
    sizes: dict[str, int] = {}
    for rel in test_files:
        try:
            sizes[rel] = (root / rel).stat().st_size
        except OSError:
            sizes[rel] = 0
    return sorted(
        test_files,
        key=lambda rel: (priority_rank.get(rel, len(priority_rank)), -sizes[rel], rel),
    )


def _module_inside_root(module: Any, root_real: Path) -> bool:
    mod_file = getattr(module, "__file__", None)
    if mod_file:
        try:
            Path(mod_file).resolve().relative_to(root_real)
            return True
        except ValueError:
            return False
    mod_paths = getattr(module, "__path__", None)
    if mod_paths:
        for entry in mod_paths:
            try:
                Path(entry).resolve().relative_to(root_real)
                return True
            except ValueError:
                continue
    return False


def _run_test_module(
    repo_root_str: str,
    rel_test_path: str,
    skip_vitest: bool,
    verbosity: int,
) -> dict[str, Any]:
    """Execute one unittest module inside isolated temp state/output directories."""
    started = time.perf_counter()
    module_name = _rel_path_to_module(rel_test_path)
    orig_cwd = os.getcwd()
    env_keys = (
        "VERA_WORKBENCH_STATE_DIR",
        "VERA_WORKBENCH_OUTPUT_ROOT",
        "ZSJH_WORKBENCH_STATE_DIR",
        "ZSJH_WORKBENCH_OUTPUT_ROOT",
        "VERA_SKIP_VITEST_SUBPROCESS",
    )
    saved_env = {key: os.environ.get(key) for key in env_keys}
    added_sys_path = False

    with tempfile.TemporaryDirectory(prefix="vera-qc-") as tmpdir:
        tmp_root = Path(tmpdir).resolve()
        state_dir = tmp_root / "state"
        output_dir = tmp_root / "output"
        state_dir.mkdir(mode=0o700)
        output_dir.mkdir(mode=0o700)

        os.environ["VERA_WORKBENCH_STATE_DIR"] = str(state_dir)
        os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = str(output_dir)
        os.environ.pop("ZSJH_WORKBENCH_STATE_DIR", None)
        os.environ.pop("ZSJH_WORKBENCH_OUTPUT_ROOT", None)
        if skip_vitest:
            os.environ["VERA_SKIP_VITEST_SUBPROCESS"] = "1"
        else:
            os.environ.pop("VERA_SKIP_VITEST_SUBPROCESS", None)

        if repo_root_str not in sys.path or sys.path[0] != repo_root_str:
            sys.path.insert(0, repo_root_str)
            added_sys_path = True
        importlib.invalidate_caches()
        os.chdir(repo_root_str)

        stream = io.StringIO()
        try:
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                loader = unittest.TestLoader()
                suite = loader.loadTestsFromName(module_name)
                result = unittest.TextTestRunner(stream=stream, verbosity=verbosity).run(suite)
            payload = {
                "file": rel_test_path,
                "module": module_name,
                "tests": result.testsRun,
                "failures": len(result.failures),
                "errors": len(result.errors),
                "skipped": len(result.skipped),
                "ok": result.wasSuccessful(),
                "seconds": round(time.perf_counter() - started, 3),
                "output": stream.getvalue(),
            }
        except Exception:
            payload = {
                "file": rel_test_path,
                "module": module_name,
                "tests": 0,
                "failures": 0,
                "errors": 1,
                "skipped": 0,
                "ok": False,
                "seconds": round(time.perf_counter() - started, 3),
                "output": stream.getvalue() + "\n" + traceback.format_exc(),
            }
        finally:
            os.chdir(orig_cwd)
            if added_sys_path and sys.path and sys.path[0] == repo_root_str:
                sys.path.pop(0)
            for key, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev

    return payload


def run_tests(
    root: Path,
    test_files: list[str],
    *,
    workers: int = 0,
    skip_vitest: bool = True,
    verbosity: int = 1,
) -> dict[str, Any]:
    root_real = root.resolve()
    root_str = str(root_real)
    started = time.perf_counter()
    if not test_files:
        return {
            "passed": True,
            "workers": 0,
            "skip_vitest": skip_vitest,
            "total_modules": 0,
            "total_tests": 0,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "wall_seconds": 0.0,
            "results": [],
        }

    scheduled = _schedule_lpt(root_real, test_files)
    effective_workers = resolve_worker_count(workers, len(scheduled))
    existing_tests_pkg = sys.modules.get("tests")
    pkg_conflict = existing_tests_pkg is not None and not _module_inside_root(existing_tests_pkg, root_real)

    results_by_file: dict[str, dict[str, Any]] = {}
    if effective_workers == 1 and not pkg_conflict:
        for rel in scheduled:
            res = _run_test_module(root_str, rel, skip_vitest, verbosity)
            results_by_file[rel] = res
    else:
        mp_ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=effective_workers, mp_context=mp_ctx) as pool:
            future_map = {
                pool.submit(_run_test_module, root_str, rel, skip_vitest, verbosity): rel
                for rel in scheduled
            }
            for future in as_completed(future_map):
                rel = future_map[future]
                try:
                    results_by_file[rel] = future.result()
                except Exception:
                    results_by_file[rel] = {
                        "file": rel,
                        "module": _rel_path_to_module(rel),
                        "tests": 0,
                        "failures": 0,
                        "errors": 1,
                        "skipped": 0,
                        "ok": False,
                        "seconds": 0.0,
                        "output": traceback.format_exc(),
                    }

    ordered_results = [results_by_file[rel] for rel in sorted(test_files)]
    total_tests = sum(int(r["tests"]) for r in ordered_results)
    failures = sum(int(r["failures"]) for r in ordered_results)
    errors = sum(int(r["errors"]) for r in ordered_results)
    skipped = sum(int(r["skipped"]) for r in ordered_results)
    passed = all(bool(r["ok"]) for r in ordered_results) and failures == 0 and errors == 0

    return {
        "passed": passed,
        "workers": effective_workers,
        "skip_vitest": skip_vitest,
        "total_modules": len(ordered_results),
        "total_tests": total_tests,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "wall_seconds": round(time.perf_counter() - started, 3),
        "results": ordered_results,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fast targeted and parallel Python test runner using a static AST import graph."
    )
    parser.add_argument(
        "--files",
        nargs="+",
        help="Changed file paths to map to affected tests (default: detect from git working tree)",
    )
    parser.add_argument(
        "--base",
        help="Also include files changed in git diff <base>...HEAD",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run all tests/test_*.py modules in parallel",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Dry-run: print resolved test files without executing them",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Parallel worker processes (default: 0 = auto, up to min(6, cpu_count))",
    )
    parser.add_argument(
        "--with-vitest",
        action="store_true",
        help="Do not set VERA_SKIP_VITEST_SUBPROCESS=1 even when frontend/ did not change",
    )
    parser.add_argument(
        "--transitive",
        action="store_true",
        help="Expand full unbounded transitive reverse imports through app-wiring hubs",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (default: auto-detected from script location)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the mtime-keyed AST import cache",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print per-module timings and verbose unittest output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir():
        print(f"Error: repository root not found: {root}", file=sys.stderr)
        return 2

    changed_files: list[str] = []
    graph_ms = 0.0
    if args.all:
        test_files = discover_all_tests(root)
        if args.files:
            changed_files = _normalize_changed_files(root, args.files)
    else:
        if args.files:
            changed_files = _normalize_changed_files(root, args.files)
        else:
            try:
                changed_files = detect_changed_files(root, base_ref=args.base)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        test_files, graph_ms = resolve_affected_tests(
            root,
            changed_files,
            transitive=args.transitive,
            use_cache=not args.no_cache,
        )

    skip_vitest = should_skip_vitest(changed_files, with_vitest=args.with_vitest)

    if args.list:
        if args.json:
            print(
                json.dumps(
                    {
                        "mode": "all" if args.all else "targeted",
                        "changed_files": changed_files,
                        "tests": test_files,
                        "skip_vitest": skip_vitest,
                        "graph_ms": graph_ms,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            for rel in test_files:
                print(rel)
        return 0

    if not test_files:
        summary = {
            "mode": "all" if args.all else "targeted",
            "changed_files": changed_files,
            "tests": [],
            "skip_vitest": skip_vitest,
            "graph_ms": graph_ms,
            "passed": True,
            "total_modules": 0,
            "total_tests": 0,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "wall_seconds": 0.0,
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"quick_check: 0 affected tests (graph {graph_ms:.1f}ms, changed={len(changed_files)})")
        return 0

    report = run_tests(
        root,
        test_files,
        workers=args.workers,
        skip_vitest=skip_vitest,
        verbosity=2 if args.verbose else 1,
    )
    report["mode"] = "all" if args.all else "targeted"
    report["changed_files"] = changed_files
    report["graph_ms"] = graph_ms

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for res in report["results"]:
            if not res["ok"]:
                print(f"\n=== FAIL {res['file']} ({res['seconds']:.2f}s) ===", file=sys.stderr)
                print(res["output"], file=sys.stderr)
            elif args.verbose:
                print(
                    f"  PASS {res['file']} "
                    f"({res['tests']} tests, {res['skipped']} skipped, {res['seconds']:.2f}s)"
                )
        status = "PASS" if report["passed"] else "FAIL"
        vitest_note = "skip" if skip_vitest else "enabled"
        graph_part = f", graph {graph_ms:.1f}ms" if not args.all else ""
        print(
            f"quick_check [{status}]: {report['total_tests']} tests across "
            f"{report['total_modules']} module(s) in {report['wall_seconds']:.2f}s "
            f"(workers={report['workers']}, vitest={vitest_note}{graph_part}, "
            f"failures={report['failures']}, errors={report['errors']}, skipped={report['skipped']})"
        )

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
