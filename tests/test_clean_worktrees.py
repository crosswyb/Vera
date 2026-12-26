import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import clean_worktrees


_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Vera Contributors",
    "GIT_AUTHOR_EMAIL": "dev@vera.invalid",
    "GIT_COMMITTER_NAME": "Vera Contributors",
    "GIT_COMMITTER_EMAIL": "dev@vera.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=_GIT_ENV,
    )
    return result.stdout.strip()


class CleanWorktreesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._template_tmp = tempfile.TemporaryDirectory(prefix="vera-cw-template-")
        tpl = Path(cls._template_tmp.name).resolve()
        cls._tpl_origin = tpl / "origin.git"
        cls._tpl_main = tpl / "main"
        subprocess.run(
            ["/bin/sh", "-e", "-c", """
git init --bare -q "$1"
git init -q -b main "$2"
git -C "$2" config user.name "Vera Contributors"
git -C "$2" config user.email "dev@vera.invalid"
git -C "$2" remote add origin "$1"
printf '.build/\\n' > "$2/.gitignore"
printf 'base\\n' > "$2/README.md"
git -C "$2" add .gitignore README.md
git -C "$2" commit -q -m "initial commit"
git -C "$2" push -q -u origin main
""", "--", str(cls._tpl_origin), str(cls._tpl_main)],
            check=True,
            capture_output=True,
            env=_GIT_ENV,
        )

    @classmethod
    def tearDownClass(cls):
        cls._template_tmp.cleanup()

    def _init_workspace(self, root: Path) -> tuple[Path, Path, Path]:
        origin = root / "origin.git"
        main_dir = root / "main"
        wt_root = root / "wt"
        tmp_root = root / "tmp"
        wt_root.mkdir()
        tmp_root.mkdir()
        shutil.copytree(self._tpl_origin, origin)
        shutil.copytree(self._tpl_main, main_dir)
        _git(main_dir, "remote", "set-url", "origin", str(origin))
        return main_dir, wt_root, tmp_root

    def _add_worktree(self, main_dir: Path, target: Path, branch: str) -> Path:
        _git(main_dir, "worktree", "add", "-q", "-b", branch, str(target), "origin/main")
        return target

    def test_scans_preserve_local_only_git_history_drafts_and_unproven_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main_dir, wt_root, tmp_root = self._init_workspace(root)
            local = wt_root / "standalone"
            _git(root, "init", str(local))
            (local / "history.txt").write_text("only copy")
            _git(local, "add", "history.txt")
            _git(local, "-c", "user.name=Vera Contributors", "-c", "user.email=dev@vera.invalid",
                 "commit", "-m", "unpublished")
            self.assertEqual(_git(local, "status", "--porcelain"), "")
            self.assertEqual(_git(local, "remote"), "")
            bare = wt_root / "nested" / "repo.git"
            _git(root, "init", "--bare", str(bare))
            draft = tmp_root / "vera-draft"
            _git(root, "init", str(draft))
            (draft / "draft.txt").write_text("unsaved")
            (tmp_root / "vera-unrelated").mkdir()
            (tmp_root / "vera-data.txt").write_text("personal")
            report = clean_worktrees.run_cleanup(
                main_dir, "origin/main", wt_root, include_orphans=True,
                include_tmp=True, tmp_root=tmp_root, cwd=root,
            )
            for entry in report["orphans"] + report["tmp_entries"]:
                with self.subTest(path=entry["path"]):
                    self.assertNotIn(entry["status"], ("orphan", "tmp_removable"))
            self.assertEqual(report["reclaimable_kb"], 0)

    def test_only_abandoned_owned_builds_are_eligible_and_git_is_rechecked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            build = root / "vera-speaker-worker-lab.abcdefgh"
            build.mkdir(mode=0o700)
            (build / "spm").mkdir()
            marker = build / ".vera-speaker-worker-build-v1"

            def status():
                return clean_worktrees.inspect_tmp_dirs(root, "vera-", [], cwd=root)[0].status

            self.assertNotEqual(status(), "tmp_removable")
            marker.write_text(f"{os.getpid()}\n")
            self.assertNotEqual(status(), "tmp_removable")
            dead = subprocess.Popen(["true"])
            dead.wait()
            marker.write_text(f"{dead.pid}\n")
            self.assertEqual(status(), "tmp_removable")
            _git(build, "init", "spm/precious")
            self.assertNotEqual(status(), "tmp_removable")

    def test_dry_run_and_apply_protect_dirty_unmerged_and_rebased(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main_dir, wt_root, tmp_root = self._init_workspace(root)

            # Set up all 5 registered worktree states + dirty orphan repo in one batched shell step.
            wt_merged = wt_root / "merged-clean"
            wt_dirty = wt_root / "merged-dirty"
            wt_untracked = wt_root / "merged-untracked"
            wt_unmerged = wt_root / "unmerged-clean"
            wt_rebased = wt_root / "rebased-clean"
            orphan_dirty = wt_root / "orphan-dirty-repo"
            tmp_with_dirty_wt = tmp_root / "vera-active-sandbox"
            wt_in_tmp = tmp_with_dirty_wt / "tree"
            subprocess.run(
                ["/bin/sh", "-e", "-c", """
main_dir="$1"; wt_root="$2"; tmp_dirty_wt="$3"
git -C "$main_dir" worktree add -q -b fix/merged-clean "$wt_root/merged-clean" origin/main
printf 'ok\\n' > "$wt_root/merged-clean/merged.txt"
git -C "$wt_root/merged-clean" add merged.txt
git -C "$wt_root/merged-clean" commit -q -m "merged clean change"
git -C "$main_dir" merge -q --ff-only fix/merged-clean
git -C "$main_dir" push -q origin main

git -C "$main_dir" worktree add -q -b fix/merged-dirty "$wt_root/merged-dirty" origin/main
printf 'unsaved edit\\n' > "$wt_root/merged-dirty/README.md"

git -C "$main_dir" worktree add -q -b fix/merged-untracked "$wt_root/merged-untracked" origin/main
printf 'draft\\n' > "$wt_root/merged-untracked/notes.txt"

git -C "$main_dir" worktree add -q -b feat/unmerged-clean "$wt_root/unmerged-clean" origin/main
printf 'wip\\n' > "$wt_root/unmerged-clean/wip.txt"
git -C "$wt_root/unmerged-clean" add wip.txt
git -C "$wt_root/unmerged-clean" commit -q -m "unmerged feature"

git -C "$main_dir" worktree add -q -b fix/rebased-clean "$wt_root/rebased-clean" origin/main
printf 'cherry\\n' > "$wt_root/rebased-clean/cherry.txt"
git -C "$wt_root/rebased-clean" add cherry.txt
git -C "$wt_root/rebased-clean" commit -q -m "cherry picked fix"
cherry_sha=$(git -C "$wt_root/rebased-clean" rev-parse HEAD)
printf 'advance\\n' > "$main_dir/main_advance.txt"
git -C "$main_dir" add main_advance.txt
git -C "$main_dir" commit -q -m "advance main before cherry-pick"
git -C "$main_dir" cherry-pick "$cherry_sha" >/dev/null
git -C "$main_dir" push -q origin main

git init -q "$wt_root/orphan-dirty-repo"
printf 'print(1)\\n' > "$wt_root/orphan-dirty-repo/draft.py"

mkdir -p "$(dirname "$tmp_dirty_wt")"
git -C "$main_dir" worktree add -q -b fix/tmp-dirty "$tmp_dirty_wt" origin/main
printf 'dirty inside tmp\\n' > "$tmp_dirty_wt/README.md"
""", "--", str(main_dir), str(wt_root), str(wt_in_tmp)],
                check=True,
                capture_output=True,
                env=_GIT_ENV,
            )

            ignored_build = wt_merged / ".build"
            ignored_build.mkdir()
            (ignored_build / "cache.bin").write_bytes(b"0" * 1024)

            # 6. Orphan directory under wt/ (clean)
            orphan_clean = wt_root / "orphan-qa"
            orphan_clean.mkdir()
            (orphan_clean / "log.txt").write_text("old log\n", encoding="utf-8")

            # 7. Prefix alone proves neither temporary ownership nor safe removal.
            tmp_plain = tmp_root / "vera-old-qa"
            tmp_plain.mkdir()
            (tmp_plain / "out.bin").write_bytes(b"1" * 512)

            # Dry-run must leave everything intact
            dry = clean_worktrees.run_cleanup(
                main_dir,
                "origin/main",
                wt_root,
                apply=False,
                include_orphans=True,
                include_tmp=True,
                tmp_root=tmp_root,
                tmp_prefix="vera-",
                cwd=root,
            )
            self.assertEqual(dry["mode"], "dry-run")
            self.assertTrue(wt_merged.exists())
            self.assertTrue(orphan_clean.exists())
            self.assertTrue(tmp_plain.exists())

            by_path = {Path(item["path"]).resolve(): item["status"] for item in dry["worktrees"]}
            self.assertEqual(by_path[wt_merged.resolve()], "removable_merged")
            self.assertEqual(by_path[wt_dirty.resolve()], "keep_dirty")
            self.assertEqual(by_path[wt_untracked.resolve()], "keep_dirty")
            self.assertEqual(by_path[wt_unmerged.resolve()], "keep_unmerged")
            self.assertEqual(by_path[wt_rebased.resolve()], "review_rebased")

            # Apply (without --include-rebased): removes merged clean wt and clean orphan.
            applied = clean_worktrees.run_cleanup(
                main_dir,
                "origin/main",
                wt_root,
                apply=True,
                include_rebased=False,
                include_orphans=True,
                include_tmp=True,
                tmp_root=tmp_root,
                tmp_prefix="vera-",
                cwd=root,
            )
            self.assertEqual(applied["actions"]["errors"], [])
            self.assertFalse(wt_merged.exists())
            self.assertFalse(orphan_clean.exists())
            self.assertTrue(tmp_plain.exists())
            self.assertIn("fix/merged-clean", applied["actions"]["deleted_branches"])

            # Protected items must survive intact
            self.assertTrue(main_dir.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_untracked.exists())
            self.assertTrue(wt_unmerged.exists())
            self.assertTrue(wt_rebased.exists())
            self.assertTrue(orphan_dirty.exists())
            self.assertTrue(tmp_with_dirty_wt.exists())
            self.assertTrue(wt_in_tmp.exists())

            # With --include-rebased, wt_rebased is removed cleanly
            applied_rebased = clean_worktrees.run_cleanup(
                main_dir,
                "origin/main",
                wt_root,
                apply=True,
                include_rebased=True,
                tmp_root=tmp_root,
                tmp_prefix="vera-",
                cwd=root,
            )
            self.assertEqual(applied_rebased["actions"]["errors"], [])
            self.assertFalse(wt_rebased.exists())

    def test_current_working_directory_is_protected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main_dir, wt_root, tmp_root = self._init_workspace(root)
            wt_cwd = self._add_worktree(main_dir, wt_root / "merged-cwd", "fix/merged-cwd")

            report = clean_worktrees.run_cleanup(
                main_dir,
                "origin/main",
                wt_root,
                apply=True,
                tmp_root=tmp_root,
                cwd=wt_cwd,
            )
            self.assertTrue(wt_cwd.exists())
            by_path = {Path(item["path"]).resolve(): item["status"] for item in report["worktrees"]}
            self.assertEqual(by_path[wt_cwd.resolve()], "protected_cwd")

    def test_apply_rechecks_head_and_branch_after_the_worktree_scan(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main, wt_root, tmp_root = self._init_workspace(root)
            changed = self._add_worktree(main, wt_root / "changed", "feat/changed")
            switched = self._add_worktree(main, wt_root / "switched", "feat/switched")
            initial_scan = clean_worktrees.inspect_worktrees(main, "origin/main", cwd=root)
            _git(changed, "commit", "--allow-empty", "-m", "unmerged work after inspection")
            _git(switched, "switch", "--detach", "HEAD")
            with patch.object(clean_worktrees, "inspect_worktrees", return_value=initial_scan):
                result = clean_worktrees.run_cleanup(
                    main, "origin/main", wt_root, apply=True, tmp_root=tmp_root, cwd=root
                )
            self.assertEqual(result["actions"]["removed_worktrees"], [])
            self.assertEqual(len(result["actions"]["errors"]), 2)
            self.assertEqual(_git(changed, "log", "-1", "--format=%s"), "unmerged work after inspection")
            self.assertEqual(_git(switched, "branch", "--show-current"), "")

    def test_apply_rechecks_base_before_removing_a_previously_merged_head(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main, wt_root, tmp_root = self._init_workspace(root)
            changed = self._add_worktree(main, wt_root / "changed", "feat/changed")
            _git(changed, "commit", "--allow-empty", "-m", "was merged before base changed")
            _git(main, "branch", "integration", "feat/changed")
            initial_scan = clean_worktrees.inspect_worktrees(main, "integration", cwd=root)
            _git(main, "branch", "-f", "integration", "main")
            with patch.object(clean_worktrees, "inspect_worktrees", return_value=initial_scan):
                result = clean_worktrees.run_cleanup(
                    main, "integration", wt_root, apply=True, tmp_root=tmp_root, cwd=root
                )
            self.assertEqual(result["actions"]["removed_worktrees"], [])
            self.assertTrue(changed.exists())

    def test_tmp_symlink_never_deletes_target_and_nested_worktree_parent_is_protected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main_dir, wt_root, tmp_root = self._init_workspace(root)

            # 1. Symlink in tmp_root pointing to a protected unmerged worktree AND to cwd
            wt_unmerged = self._add_worktree(main_dir, wt_root / "unmerged-target", "feat/unmerged-target")
            (wt_unmerged / "keep.txt").write_text("precious\n", encoding="utf-8")
            _git(wt_unmerged, "add", "keep.txt")
            _git(wt_unmerged, "commit", "-m", "precious unmerged work")

            sym_to_wt = tmp_root / "vera-link-wt"
            sym_to_wt.symlink_to(wt_unmerged)
            cwd_dir = root / "active-cwd"
            cwd_dir.mkdir()
            (cwd_dir / "cwd.txt").write_text("cwd\n", encoding="utf-8")
            sym_to_cwd = tmp_root / "vera-link-cwd"
            sym_to_cwd.symlink_to(cwd_dir)

            # 2. Nested registered worktree wt/feature/task -> wt/feature MUST NOT be treated as orphan!
            nested_parent = wt_root / "feature"
            nested_parent.mkdir()
            nested_wt = self._add_worktree(main_dir, nested_parent / "task", "feat/nested-task")
            (nested_wt / "nested.txt").write_text("nested work\n", encoding="utf-8")
            _git(nested_wt, "add", "nested.txt")
            _git(nested_wt, "commit", "-m", "nested commit")

            # 3. Unregistered directory with broken .git (git status fails) -> MUST fail closed (keep_error)!
            broken_git = wt_root / "broken-git-dir"
            broken_git.mkdir()
            (broken_git / ".git").write_text("gitdir: /nonexistent/path/to/gitdir\n", encoding="utf-8")
            (broken_git / "important.txt").write_text("keep\n", encoding="utf-8")

            report = clean_worktrees.run_cleanup(
                main_dir,
                "origin/main",
                wt_root,
                apply=True,
                include_orphans=True,
                include_tmp=True,
                tmp_root=tmp_root,
                tmp_prefix="vera-",
                cwd=cwd_dir,
            )

            tmp_by_path = {item["path"]: item["status"] for item in report["tmp_entries"]}
            self.assertEqual(tmp_by_path[str(sym_to_wt)], "skipped_symlink")
            self.assertEqual(tmp_by_path[str(sym_to_cwd)], "skipped_symlink")
            self.assertTrue(wt_unmerged.exists() and (wt_unmerged / "keep.txt").read_text() == "precious\n")
            self.assertTrue(cwd_dir.exists() and (cwd_dir / "cwd.txt").read_text() == "cwd\n")

            orphans_by_path = {Path(item["path"]).resolve(): item["status"] for item in report["orphans"]}
            self.assertEqual(orphans_by_path[nested_parent.resolve()], "protected_ancestor")
            self.assertEqual(orphans_by_path[broken_git.resolve()], "keep_error")
            self.assertTrue(nested_wt.exists() and (nested_wt / "nested.txt").read_text() == "nested work\n")
            self.assertTrue(broken_git.exists() and (broken_git / "important.txt").read_text() == "keep\n")

    def test_abandoned_coreml_scratch_removed_only_when_worker_inactive_and_valid(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scratch = root / "vera-spk-coreml-aB12cD"
            scratch.mkdir(mode=0o700)
            bundle = scratch / "ls_eend_dih3_step.mlmodelc"
            bundle.mkdir(mode=0o755)
            (bundle / "metadata.json").write_text("{}", encoding="utf-8")

            def status():
                return clean_worktrees.inspect_tmp_dirs(root, "vera-", [], cwd=root)[0].status

            with patch.object(clean_worktrees, "_speaker_worker_running", return_value=True):
                self.assertEqual(status(), "protected_tmp")

            with patch.object(clean_worktrees, "_speaker_worker_running", return_value=False):
                self.assertEqual(status(), "tmp_removable")

                # World-readable scratch root or unexpected file/symlink must fail closed.
                scratch.chmod(0o755)
                self.assertEqual(status(), "protected_tmp")
                scratch.chmod(0o700)
                self.assertEqual(status(), "tmp_removable")

                extra = scratch / "notes.txt"
                extra.write_text("keep", encoding="utf-8")
                self.assertEqual(status(), "protected_tmp")
                extra.unlink()

                sym = bundle / "escape-link"
                sym.symlink_to(root)
                self.assertEqual(status(), "protected_tmp")
                sym.unlink()
                self.assertEqual(status(), "tmp_removable")

    def test_worker_probe_errors_cannot_authorize_scratch_removal(self):
        with tempfile.TemporaryDirectory() as td:
            scratch = Path(td) / "vera-spk-coreml-fixture"
            (scratch / "Embedding.mlmodelc").mkdir(parents=True)
            scratch.chmod(0o700)
            for returncode in (0, 1, 2, 3, -9):
                with self.subTest(returncode=returncode), patch.object(
                    clean_worktrees.subprocess, "run", return_value=subprocess.CompletedProcess([], returncode)
                ):
                    self.assertEqual(clean_worktrees._abandoned_build(scratch), returncode == 1)
            with patch.object(clean_worktrees.subprocess, "run", side_effect=FileNotFoundError):
                self.assertFalse(clean_worktrees._abandoned_build(scratch))

    def test_parallel_inspection_caches_speaker_worker_check_and_avoids_duplicate_apply_scan(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            main_dir, wt_root, tmp_root = self._init_workspace(root)

            # Multiple CoreML scratch dirs -> _speaker_worker_running must only be probed once per pass.
            for suffix in ("c3", "a1", "b2"):
                scratch = tmp_root / f"vera-spk-coreml-{suffix}"
                scratch.mkdir(mode=0o700)
                bundle = scratch / "FBank.mlmodelc"
                bundle.mkdir(mode=0o755)
                (bundle / "metadata.json").write_text("{}", encoding="utf-8")

            with patch.object(clean_worktrees, "_speaker_worker_running", return_value=False) as mock_running:
                items = clean_worktrees.inspect_tmp_dirs(tmp_root, "vera-", [], cwd=root)
                self.assertEqual(mock_running.call_count, 1)
                self.assertEqual(
                    [Path(item.path).name for item in items],
                    ["vera-spk-coreml-a1", "vera-spk-coreml-b2", "vera-spk-coreml-c3"],
                )
                self.assertTrue(all(item.status == "tmp_removable" for item in items))

            # Multiple worktrees & orphans -> deterministic sorted output and single inspect_worktrees on apply.
            self._add_worktree(main_dir, wt_root / "z-branch", "fix/z-branch")
            self._add_worktree(main_dir, wt_root / "a-branch", "fix/a-branch")
            for name in ("orphan-z", "orphan-a"):
                d = wt_root / name
                d.mkdir()
                (d / "note.txt").write_text("ok", encoding="utf-8")

            with patch.object(
                clean_worktrees,
                "inspect_worktrees",
                wraps=clean_worktrees.inspect_worktrees,
            ) as spy_inspect:
                report = clean_worktrees.run_cleanup(
                    main_dir,
                    "origin/main",
                    wt_root,
                    apply=True,
                    include_orphans=True,
                    include_tmp=True,
                    tmp_root=tmp_root,
                    cwd=root,
                )
                self.assertEqual(spy_inspect.call_count, 1)

            self.assertEqual(report["actions"]["errors"], [])
            non_main_names = [
                Path(item["path"]).name
                for item in report["worktrees"]
                if item["status"] != "protected_main"
            ]
            self.assertEqual(non_main_names, ["a-branch", "z-branch"])
            self.assertEqual(
                [Path(item["path"]).name for item in report["orphans"]],
                ["orphan-a", "orphan-z"],
            )

    def test_repository_guard_scandir_preserves_symlink_bare_and_permission_invariants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()

            # 1. Symlink loop inside clean directory must not hang or follow symlink.
            clean_dir = root / "clean-with-loop"
            sub = clean_dir / "nested"
            sub.mkdir(parents=True)
            (sub / "loop").symlink_to(clean_dir)
            self.assertIsNone(clean_worktrees._repository_guard(clean_dir))

            # 2. Replaced .git directory on a registered worktree fails closed.
            fake_reg = root / "replaced-reg"
            (fake_reg / ".git").mkdir(parents=True)
            self.assertEqual(
                clean_worktrees._repository_guard(fake_reg, registered=True),
                ("keep_error", "registered worktree metadata replaced"),
            )

            # 3. Symlink to a git repo inside clean dir must NOT be followed into external dir,
            #    while a direct `.git` symlink-to-dir at the directory itself is still detected.
            ext_repo = root / "external-repo"
            _git(root, "init", str(ext_repo))
            (clean_dir / "ext-link").symlink_to(ext_repo)
            self.assertIsNone(clean_worktrees._repository_guard(clean_dir))

            git_sym_host = root / "git-sym-host"
            git_sym_host.mkdir()
            (git_sym_host / ".git").symlink_to(ext_repo / ".git")
            guard = clean_worktrees._repository_guard(git_sym_host)
            self.assertIsNotNone(guard)
            self.assertEqual(guard[0], "protected_git")

            # 4. Unreadable subdirectory fails closed with keep_error.
            locked = root / "locked-parent"
            secret_sub = locked / "no-access"
            secret_sub.mkdir(parents=True)
            secret_sub.chmod(0o000)
            try:
                guard = clean_worktrees._repository_guard(locked)
                self.assertIsNotNone(guard)
                self.assertEqual(guard[0], "keep_error")
            finally:
                secret_sub.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
