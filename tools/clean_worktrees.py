#!/usr/bin/env python3
"""Inspect and safely clean merged Git worktrees and temporary build leftovers.

Defaults to read-only dry-run mode. Pass --apply to actually remove items.
Never removes the main worktree, dirty worktrees (staged/unstaged/untracked),
or branches with unmerged commits.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

_INSPECT_WORKERS = 8
_COREML_SCRATCH_RE = re.compile(r"vera-spk-coreml-[A-Za-z0-9_-]+")
_REPO_GUARD_NAMES = frozenset({"HEAD", "objects", "refs", ".git"})


@dataclass
class WorktreeItem:
    path: str
    branch: str
    head: str
    size_kb: int
    status: str
    reason: str
    dirty_tracked: int = 0
    untracked: int = 0
    ahead: int = 0


@dataclass
class DirItem:
    path: str
    size_kb: int
    status: str
    reason: str


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _dir_size_kb(path: Path) -> int:
    if not path.exists():
        return 0
    result = subprocess.run(
        ["du", "-sk", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return 0
    try:
        return int(result.stdout.split()[0])
    except ValueError:
        return 0


def _format_size(size_kb: int) -> str:
    if size_kb >= 1024 * 1024:
        return f"{size_kb / (1024 * 1024):.2f} GB"
    if size_kb >= 1024:
        return f"{size_kb / 1024:.1f} MB"
    return f"{size_kb} KB"


def resolve_main_repo(repo_arg: str | None) -> Path:
    probe = Path(repo_arg).resolve() if repo_arg else Path(__file__).resolve().parent
    result = _run_git(probe, "rev-parse", "--git-common-dir")
    if result.returncode != 0:
        raise RuntimeError(f"Not inside a Git repository: {probe}")
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (probe / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    return common_dir.parent


def resolve_base_ref(main_dir: Path, base_arg: str | None) -> str:
    candidates = [base_arg] if base_arg else ["origin/main", "main"]
    for ref in candidates:
        if ref and _run_git(main_dir, "rev-parse", "--verify", f"{ref}^{{commit}}").returncode == 0:
            return ref
    raise RuntimeError(f"Unable to resolve base ref from: {candidates}")


def parse_worktree_list(main_dir: Path) -> list[dict[str, str | bool]]:
    result = _run_git(main_dir, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git worktree list failed")
    entries: list[dict[str, str | bool]] = []
    current: dict[str, str | bool] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        parts = line.split(" ", 1)
        key = parts[0]
        current[key] = parts[1] if len(parts) > 1 else True
    if current:
        entries.append(current)
    return entries


def _git_status_counts(worktree_path: Path, head: str, branch: str) -> tuple[int, int] | None:
    result = _run_git(worktree_path, "status", "--porcelain=v2", "--branch", "--untracked-files=normal")
    if result.returncode != 0:
        return None
    lines = result.stdout.splitlines()
    if f"# branch.oid {head}" not in lines or f"# branch.head {branch}" not in lines:
        return None
    dirty_tracked = 0
    untracked = 0
    for line in lines:
        if line.startswith("# "):
            continue
        if line.startswith("? "):
            untracked += 1
        elif line.strip():
            dirty_tracked += 1
    return dirty_tracked, untracked


def _is_path_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _registered_worktree_paths(entries: list[dict[str, str | bool]]) -> set[Path]:
    registered_paths: set[Path] = set()
    for entry in entries:
        wt_path = Path(str(entry["worktree"]))
        registered_paths.add(wt_path.resolve() if wt_path.exists() else wt_path)
    return registered_paths


def _merge_status(main_dir: Path, base_ref: str, head: str) -> str:
    ancestor = _run_git(main_dir, "merge-base", "--is-ancestor", head, base_ref)
    if ancestor.returncode == 0:
        return "removable_merged"
    if ancestor.returncode == 1:
        cherry = _run_git(main_dir, "cherry", base_ref, head)
        lines = [line for line in cherry.stdout.splitlines() if line.strip()]
        if cherry.returncode == 0 and lines and all(line.startswith("-") for line in lines):
            return "review_rebased"
    return "keep_unmerged"


def _inspect_single_worktree(
    entry: dict[str, str | bool],
    main_dir: Path,
    main_real: Path,
    base_ref: str,
    cwd_real: Path,
) -> WorktreeItem:
    raw_path = str(entry["worktree"])
    wt_path = Path(raw_path)
    wt_real = wt_path.resolve() if wt_path.exists() else wt_path

    raw_branch = str(entry.get("branch", ""))
    branch = raw_branch.removeprefix("refs/heads/") if raw_branch else "(detached)"
    head = str(entry.get("HEAD", ""))

    if wt_real == main_real:
        return WorktreeItem(str(wt_real), branch, head, 0, "protected_main", "main repository")

    if not wt_path.exists():
        return WorktreeItem(raw_path, branch, head, 0, "prunable", "directory missing on disk")

    size_kb = _dir_size_kb(wt_real)

    if _is_path_inside(cwd_real, wt_real):
        return WorktreeItem(str(wt_real), branch, head, size_kb, "protected_cwd", "current working directory")

    counts = _git_status_counts(wt_real, head, branch)
    if counts is None:
        return WorktreeItem(str(wt_real), branch, head, size_kb, "keep_error", "git status failed or checkout changed")

    dirty_tracked, untracked = counts
    if dirty_tracked > 0 or untracked > 0:
        return WorktreeItem(
            str(wt_real),
            branch,
            head,
            size_kb,
            "keep_dirty",
            f"{dirty_tracked} modified, {untracked} untracked",
            dirty_tracked=dirty_tracked,
            untracked=untracked,
        )

    merge_status = _merge_status(main_dir, base_ref, head)
    if merge_status == "removable_merged":
        return WorktreeItem(str(wt_real), branch, head, size_kb, "removable_merged", f"merged into {base_ref}")

    ahead_res = _run_git(main_dir, "rev-list", "--count", f"{base_ref}..{head}")
    ahead = int(ahead_res.stdout.strip()) if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit() else 1

    if merge_status == "review_rebased":
        return WorktreeItem(
            str(wt_real),
            branch,
            head,
            size_kb,
            "review_rebased",
            f"{ahead} commit(s) appear cherry-picked/rebased into {base_ref}",
            ahead=ahead,
        )
    return WorktreeItem(
        str(wt_real),
        branch,
        head,
        size_kb,
        "keep_unmerged",
        f"{ahead} unmerged commit(s) ahead of {base_ref}",
        ahead=ahead,
    )


def inspect_worktrees(
    main_dir: Path,
    base_ref: str,
    cwd: Path | None = None,
) -> tuple[list[WorktreeItem], set[Path]]:
    entries = parse_worktree_list(main_dir)
    main_real = main_dir.resolve()
    cwd_real = (cwd or Path.cwd()).resolve()
    registered_paths = _registered_worktree_paths(entries)

    def _sort_key(entry: dict[str, str | bool]) -> tuple[int, str]:
        wt_path = Path(str(entry["worktree"]))
        wt_real = wt_path.resolve() if wt_path.exists() else wt_path
        return (0 if wt_real == main_real else 1, str(wt_real))

    ordered_entries = sorted(entries, key=_sort_key)

    if len(ordered_entries) <= 1:
        items = [
            _inspect_single_worktree(entry, main_dir, main_real, base_ref, cwd_real)
            for entry in ordered_entries
        ]
    else:
        with ThreadPoolExecutor(max_workers=min(_INSPECT_WORKERS, len(ordered_entries))) as pool:
            items = list(
                pool.map(
                    lambda entry: _inspect_single_worktree(entry, main_dir, main_real, base_ref, cwd_real),
                    ordered_entries,
                )
            )

    return items, registered_paths


def _repository_guard(root: Path, *, registered: bool = False) -> tuple[str, str] | None:
    """A clean status does not establish that local refs or stashes are backed up."""
    root_str = str(root)
    stack = [root_str]
    special_names = _REPO_GUARD_NAMES
    try:
        while stack:
            dirpath = stack.pop()
            found: dict[str, bool] | None = None
            subdirs: list[str] = []

            with os.scandir(dirpath) as entries:
                for entry in entries:
                    name = entry.name
                    if name in special_names:
                        if found is None:
                            found = {}
                        try:
                            found[name] = entry.is_dir(follow_symlinks=True)
                        except OSError:
                            found[name] = False
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(entry.path)

            if found is not None:
                if found.get("HEAD") is False and found.get("objects") is True and found.get("refs") is True:
                    return "protected_git", f"contains bare repository: {dirpath}"
                git_is_dir = found.get(".git")
                if git_is_dir is not None:
                    if registered and dirpath == root_str:
                        if git_is_dir:
                            return "keep_error", "registered worktree metadata replaced"
                    else:
                        if not git_is_dir and _run_git(Path(dirpath), "rev-parse", "--git-dir").returncode:
                            return "keep_error", f"unresolved git metadata: {dirpath}"
                        return "protected_git", f"contains independent git metadata: {dirpath}"

            if subdirs:
                stack.extend(subdirs)
    except OSError as exc:
        return "keep_error", f"unable to inspect directory: {exc}"
    return None


_COREML_BUNDLE_NAMES = frozenset({
    "ls_eend_dih3_step.mlmodelc",
    "FBank.mlmodelc",
    "Embedding.mlmodelc",
})


def _speaker_worker_running() -> bool:
    try:
        result = subprocess.run(
            ["pgrep", "-u", str(os.geteuid()), "-x", "SpeakerWorker"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return True
    # Only exit status 1 positively establishes that no worker matched.
    return result.returncode != 1


def _abandoned_coreml_scratch(path: Path, *, speaker_worker_running: bool | None = None) -> bool:
    if not _COREML_SCRATCH_RE.fullmatch(path.name):
        return False
    running = _speaker_worker_running() if speaker_worker_running is None else speaker_worker_running
    if running:
        return False
    try:
        root = path.lstat()
        if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.geteuid() or root.st_mode & 0o077:
            return False
        children = list(path.iterdir())
        for child in children:
            cinfo = child.lstat()
            if (
                child.name not in _COREML_BUNDLE_NAMES
                or not stat.S_ISDIR(cinfo.st_mode)
                or cinfo.st_uid != os.geteuid()
            ):
                return False
            for dirpath, dirs, files in os.walk(child, followlinks=False):
                parent_path = Path(dirpath)
                for entry_name in (*dirs, *files):
                    einfo = (parent_path / entry_name).lstat()
                    if stat.S_ISLNK(einfo.st_mode) or einfo.st_uid != os.geteuid():
                        return False
        return True
    except OSError:
        return False


def _abandoned_build(path: Path, *, speaker_worker_running: bool | None = None) -> bool:
    """Only disposable Swift builds and orphaned CoreML worker scratch dirs opt in."""
    if _abandoned_coreml_scratch(path, speaker_worker_running=speaker_worker_running):
        return True
    if not re.fullmatch(r"vera-speaker-worker-lab\.[a-zA-Z0-9]{8}", path.name):
        return False
    try:
        root = path.lstat()
        if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.geteuid() or root.st_mode & 0o077:
            return False
        marker = path / ".vera-speaker-worker-build-v1"
        if any(child.name not in {marker.name, "spm", "host"} for child in path.iterdir()):
            return False
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                return False
            data = stream.read(16)
        if not re.fullmatch(rb"[1-9][0-9]{0,8}\n", data):
            return False
        try:
            os.kill(int(data), 0)
        except ProcessLookupError:
            return True
    except OSError:
        return False
    return False


def inspect_orphans(wt_root: Path, registered_paths: set[Path], cwd: Path | None = None) -> list[DirItem]:
    if not wt_root.is_dir():
        return []
    cwd_real = (cwd or Path.cwd()).resolve()
    sorted_registered = sorted(registered_paths)
    ordered_slots: list[DirItem | Path] = []
    candidates: list[tuple[int, Path]] = []

    for child in sorted(wt_root.iterdir()):
        if child.is_symlink():
            ordered_slots.append(DirItem(str(child), 0, "skipped_symlink", "symbolic link skipped under wt/"))
            continue
        if not child.is_dir():
            continue
        child_real = child.resolve()
        if child_real in registered_paths:
            continue
        candidates.append((len(ordered_slots), child_real))
        ordered_slots.append(child_real)

    def _inspect_candidate(child_real: Path) -> DirItem:
        size_kb = _dir_size_kb(child_real)
        if _is_path_inside(cwd_real, child_real):
            return DirItem(str(child_real), size_kb, "protected_cwd", "current working directory")
        nested_registered = [reg for reg in sorted_registered if _is_path_inside(reg, child_real)]
        if nested_registered:
            return DirItem(
                str(child_real),
                size_kb,
                "protected_ancestor",
                f"contains registered worktree: {nested_registered[0]}",
            )
        guard = _repository_guard(child_real)
        if guard:
            return DirItem(str(child_real), size_kb, *guard)
        return DirItem(str(child_real), size_kb, "orphan", "unregistered directory under wt/")

    if len(candidates) == 1:
        slot_idx, child_real = candidates[0]
        ordered_slots[slot_idx] = _inspect_candidate(child_real)
    elif len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=min(_INSPECT_WORKERS, len(candidates))) as pool:
            inspected = list(pool.map(_inspect_candidate, [child_real for _, child_real in candidates]))
        for (slot_idx, _), item in zip(candidates, inspected):
            ordered_slots[slot_idx] = item

    return [item for item in ordered_slots if isinstance(item, DirItem)]


def inspect_tmp_dirs(
    tmp_root: Path,
    prefix: str,
    protected_wt_paths: list[Path],
    cwd: Path | None = None,
    *,
    main_dir: Path | None = None,
    registered_paths: set[Path] | None = None,
) -> list[DirItem]:
    if not tmp_root.is_dir() or not prefix:
        return []
    cwd_real = (cwd or Path.cwd()).resolve()
    protected_all: list[Path] = [p.resolve() for p in protected_wt_paths]
    if main_dir is not None:
        protected_all.append(main_dir.resolve())
    if registered_paths:
        protected_all.extend(p.resolve() for p in registered_paths)

    entries = sorted(p for p in tmp_root.iterdir() if p.name.startswith(prefix))
    if not entries:
        return []

    has_coreml_candidate = any(
        _COREML_SCRATCH_RE.fullmatch(entry.name) and not entry.is_symlink()
        for entry in entries
    )
    speaker_worker_running = _speaker_worker_running() if has_coreml_candidate else None

    def _inspect_entry(entry: Path) -> DirItem:
        if entry.is_symlink():
            return DirItem(str(entry), 0, "skipped_symlink", f"symbolic link skipped in {tmp_root}")
        entry_real = entry.resolve() if entry.exists() else entry
        size_kb = _dir_size_kb(entry_real)
        if entry.is_dir():
            if _is_path_inside(cwd_real, entry_real):
                return DirItem(str(entry_real), size_kb, "protected_cwd", "contains current working directory")
            blocked = [
                p for p in protected_all
                if _is_path_inside(p, entry_real) or _is_path_inside(entry_real, p)
            ]
            if blocked:
                return DirItem(
                    str(entry_real),
                    size_kb,
                    "protected_tmp",
                    f"overlaps protected path: {blocked[0]}",
                )
        if not _abandoned_build(entry_real, speaker_worker_running=speaker_worker_running):
            return DirItem(str(entry_real), size_kb, "protected_tmp", "no verified abandoned build")
        guard = _repository_guard(entry_real)
        if guard:
            return DirItem(str(entry_real), size_kb, *guard)
        return DirItem(str(entry_real), size_kb, "tmp_removable", "abandoned Vera worker build")

    if len(entries) == 1:
        return [_inspect_entry(entries[0])]
    with ThreadPoolExecutor(max_workers=min(_INSPECT_WORKERS, len(entries))) as pool:
        return list(pool.map(_inspect_entry, entries))


def _remove_worktree_safe(main_dir: Path, item: WorktreeItem, base_ref: str) -> tuple[bool, str]:
    wt_path = Path(item.path)
    if wt_path.is_symlink() or not (wt_path / ".git").is_file() or (wt_path / ".git").is_symlink():
        return False, "refused: worktree path or metadata replaced"
    guard = _repository_guard(wt_path, registered=True)
    if guard:
        return False, guard[1]
    if _merge_status(main_dir, base_ref, item.head) != item.status:
        return False, "refused: merge status changed before removal"
    counts = _git_status_counts(wt_path, item.head, item.branch)
    if counts is None:
        return False, "refused: git status failed or checkout changed before removal"
    if counts[0] > 0 or counts[1] > 0:
        return False, f"refused: worktree became dirty ({counts[0]} modified, {counts[1]} untracked)"

    res = _run_git(main_dir, "worktree", "remove", str(wt_path))
    if res.returncode == 0:
        return True, "removed"

    return False, res.stderr.strip() or "git worktree remove failed"


def _delete_merged_branches(main_dir: Path, base_ref: str) -> tuple[list[str], list[str]]:
    merged_res = _run_git(main_dir, "branch", "--merged", base_ref, "--format=%(refname:short)")
    if merged_res.returncode != 0:
        return [], []

    checked_out: set[str] = set()
    for entry in parse_worktree_list(main_dir):
        raw_branch = str(entry.get("branch", ""))
        if raw_branch.startswith("refs/heads/"):
            checked_out.add(raw_branch.removeprefix("refs/heads/"))

    deleted: list[str] = []
    skipped: list[str] = []
    for branch in merged_res.stdout.splitlines():
        branch = branch.strip()
        if not branch or branch == "main" or branch in checked_out:
            continue
        res = _run_git(main_dir, "branch", "-d", branch)
        if res.returncode == 0:
            deleted.append(branch)
        else:
            skipped.append(branch)
    return deleted, skipped


def run_cleanup(
    main_dir: Path,
    base_ref: str,
    wt_root: Path,
    *,
    apply: bool = False,
    include_rebased: bool = False,
    include_orphans: bool = False,
    include_tmp: bool = False,
    tmp_root: Path = Path("/private/tmp"),
    tmp_prefix: str = "vera-",
    cwd: Path | None = None,
) -> dict[str, object]:
    wt_items, registered_paths = inspect_worktrees(main_dir, base_ref, cwd=cwd)
    orphan_items = inspect_orphans(wt_root, registered_paths, cwd=cwd)

    removable_statuses = {"removable_merged"}
    if include_rebased:
        removable_statuses.add("review_rebased")

    protected_wt_paths = [
        Path(item.path)
        for item in wt_items
        if item.status not in removable_statuses and item.status != "prunable"
    ]
    tmp_items = inspect_tmp_dirs(
        tmp_root,
        tmp_prefix,
        protected_wt_paths,
        cwd=cwd,
        main_dir=main_dir,
        registered_paths=registered_paths,
    )

    planned_wt = [item for item in wt_items if item.status in removable_statuses]
    planned_orphans = [item for item in orphan_items if item.status == "orphan"] if include_orphans else []
    planned_tmp = [item for item in tmp_items if item.status == "tmp_removable"] if include_tmp else []

    reclaimable_kb = (
        sum(i.size_kb for i in planned_wt)
        + sum(i.size_kb for i in planned_orphans)
        + sum(i.size_kb for i in planned_tmp)
    )

    actions: dict[str, object] = {
        "removed_worktrees": [],
        "removed_orphans": [],
        "removed_tmp": [],
        "deleted_branches": [],
        "errors": [],
    }

    if apply:
        cwd_real = (cwd or Path.cwd()).resolve()
        main_real = main_dir.resolve()
        wt_root_real = wt_root.resolve() if wt_root.exists() else wt_root
        tmp_root_real = tmp_root.resolve() if tmp_root.exists() else tmp_root

        for item in planned_wt:
            ok, msg = _remove_worktree_safe(main_dir, item, base_ref)
            if ok:
                actions["removed_worktrees"].append({"path": item.path, "branch": item.branch, "note": msg})
            else:
                actions["errors"].append({"path": item.path, "error": msg})

        if planned_orphans or planned_tmp:
            # Re-read live worktree registration before deleting orphans or tmp paths.
            fresh_registered = _registered_worktree_paths(parse_worktree_list(main_dir))
            guard_paths = [main_real, *(p.resolve() for p in fresh_registered)]

            def _guard_delete_target(target: Path, expected_parent: Path) -> str | None:
                if target.is_symlink():
                    return "refused: target is a symbolic link"
                if target.parent.resolve() != expected_parent:
                    return f"refused: target escaped expected root {expected_parent}"
                target_real = target.resolve()
                if _is_path_inside(cwd_real, target_real):
                    return f"refused: target contains current working directory {cwd_real}"
                for protected in guard_paths:
                    if _is_path_inside(protected, target_real) or _is_path_inside(target_real, protected):
                        return f"refused: target overlaps protected path {protected}"
                guard = _repository_guard(target)
                return guard[1] if guard else None

            for item in planned_orphans:
                target = Path(item.path)
                err = _guard_delete_target(target, wt_root_real)
                if err:
                    actions["errors"].append({"path": item.path, "error": err})
                    continue
                try:
                    shutil.rmtree(target)
                    actions["removed_orphans"].append(item.path)
                except OSError as exc:
                    actions["errors"].append({"path": item.path, "error": str(exc)})

            for item in planned_tmp:
                target = Path(item.path)
                err = _guard_delete_target(target, tmp_root_real)
                if not err and not _abandoned_build(target):
                    err = "refused: abandoned build could not be verified"
                if err:
                    actions["errors"].append({"path": item.path, "error": err})
                    continue
                try:
                    shutil.rmtree(target)
                    actions["removed_tmp"].append(item.path)
                except OSError as exc:
                    actions["errors"].append({"path": item.path, "error": str(exc)})

        _run_git(main_dir, "worktree", "prune")
        deleted_branches, _ = _delete_merged_branches(main_dir, base_ref)
        actions["deleted_branches"] = deleted_branches

    return {
        "mode": "apply" if apply else "dry-run",
        "main_repo": str(main_dir),
        "base_ref": base_ref,
        "wt_root": str(wt_root),
        "reclaimable_kb": reclaimable_kb,
        "worktrees": [asdict(i) for i in wt_items],
        "orphans": [asdict(i) for i in orphan_items],
        "tmp_entries": [asdict(i) for i in tmp_items],
        "actions": actions,
    }


def _print_report(report: dict[str, object], args: argparse.Namespace) -> None:
    mode_label = "APPLY" if report["mode"] == "apply" else "DRY-RUN (no files deleted)"
    print(f"=== Vera Worktree Cleanup [{mode_label}] ===")
    print(f"Main repo : {report['main_repo']}")
    print(f"Base ref  : {report['base_ref']}")
    print(f"WT root   : {report['wt_root']}")

    worktrees: list[dict[str, object]] = report["worktrees"]  # type: ignore[assignment]
    non_main = [w for w in worktrees if w["status"] != "protected_main"]
    print(f"\nRegistered worktrees (excluding main): {len(non_main)}")
    for item in non_main:
        size = _format_size(int(item["size_kb"]))
        print(f"  [{item['status']:16}] {size:>9}  {item['branch']:36}  {item['path']} ({item['reason']})")

    orphans: list[dict[str, object]] = report["orphans"]  # type: ignore[assignment]
    if orphans:
        print(f"\nUnregistered directories under wt/: {len(orphans)}")
        for item in orphans:
            size = _format_size(int(item["size_kb"]))
            print(f"  [{item['status']:16}] {size:>9}  {item['path']} ({item['reason']})")

    tmp_entries: list[dict[str, object]] = report["tmp_entries"]  # type: ignore[assignment]
    if tmp_entries:
        tot_tmp_kb = sum(int(i["size_kb"]) for i in tmp_entries)
        removable_tmp = [i for i in tmp_entries if i["status"] == "tmp_removable"]
        protected_tmp = [i for i in tmp_entries if i["status"] != "tmp_removable"]
        print(
            f"\nTemporary entries ({args.tmp_root}/{args.tmp_prefix}*): "
            f"{len(removable_tmp)} removable, {len(protected_tmp)} protected, total {_format_size(tot_tmp_kb)}"
        )

    reclaimable = _format_size(int(report["reclaimable_kb"]))
    if report["mode"] == "dry-run":
        print(f"\nSelected to reclaim under current flags: {reclaimable}")
        print("Re-run with --apply to remove merged clean worktrees (add --include-orphans / --include-tmp as needed).")
    else:
        actions: dict[str, object] = report["actions"]  # type: ignore[assignment]
        print(
            f"\nDone: removed {len(actions['removed_worktrees'])} worktree(s), "
            f"{len(actions['removed_orphans'])} orphan(s), "
            f"{len(actions['removed_tmp'])} tmp entry(ies), "
            f"{len(actions['deleted_branches'])} merged branch(es)."
        )
        if actions["errors"]:
            print("Errors:")
            for err in actions["errors"]:
                print(f"  - {err['path']}: {err['error']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely inspect and remove merged, clean Git worktrees and temporary leftovers."
    )
    parser.add_argument("--repo", help="Path inside the Vera repository (default: auto-detect)")
    parser.add_argument("--wt-root", help="Sibling worktree directory to scan for orphans (default: <main>/../wt)")
    parser.add_argument("--base", help="Base ref to check merge status against (default: origin/main, fallback main)")
    parser.add_argument("--apply", action="store_true", help="Actually delete selected targets (default: dry-run)")
    parser.add_argument(
        "--include-rebased",
        action="store_true",
        help="Also remove clean worktrees whose commits appear cherry-picked/rebased into base via git cherry",
    )
    parser.add_argument(
        "--include-orphans",
        action="store_true",
        help="Also remove unregistered directories inside wt/ that contain no Git repositories",
    )
    parser.add_argument(
        "--include-tmp",
        action="store_true",
        help="Also remove verified abandoned Vera worker builds matching --tmp-prefix in --tmp-root",
    )
    parser.add_argument("--tmp-root", default="/private/tmp", help="Temp directory to scan (default: /private/tmp)")
    parser.add_argument("--tmp-prefix", default="vera-", help="Temp entry prefix to scan (default: vera-)")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        main_dir = resolve_main_repo(args.repo)
        base_ref = resolve_base_ref(main_dir, args.base)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    wt_root = Path(args.wt_root).resolve() if args.wt_root else (main_dir.parent / "wt")
    report = run_cleanup(
        main_dir,
        base_ref,
        wt_root,
        apply=args.apply,
        include_rebased=args.include_rebased,
        include_orphans=args.include_orphans,
        include_tmp=args.include_tmp,
        tmp_root=Path(args.tmp_root),
        tmp_prefix=args.tmp_prefix,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report, args)

    actions: dict[str, object] = report["actions"]  # type: ignore[assignment]
    return 1 if actions["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
