"""Tests for parallel CoW release packaging in native/scripts/package-distribution.sh."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_SCRIPT = REPO_ROOT / "native/scripts/package-distribution.sh"
PRIVACY_SCRIPT = REPO_ROOT / "tools/release_privacy.py"


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _create_synthetic_repo(root: Path, *, payload_bytes: int = 8192) -> tuple[Path, Path]:
    """Create a minimal clean git repository + ad-hoc signed synthetic .app bundle."""
    repo = root / "repo"
    (repo / "native/scripts").mkdir(parents=True)
    (repo / "tools").mkdir(parents=True)
    shutil.copy2(PACKAGE_SCRIPT, repo / "native/scripts/package-distribution.sh")
    shutil.copy2(PRIVACY_SCRIPT, repo / "tools/release_privacy.py")
    (repo / "native/DISTRIBUTION.md").write_text(
        "# Vera Synthetic Distribution Guide\n\nSynthetic test instructions only.\n",
        encoding="utf-8",
    )

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Vera Contributors",
        "GIT_AUTHOR_EMAIL": "dev@vera.invalid",
        "GIT_COMMITTER_NAME": "Vera Contributors",
        "GIT_COMMITTER_EMAIL": "dev@vera.invalid",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "Synthetic fixture repo"],
        check=True,
        env=git_env,
    )

    app = root / "input/真实交互.app"
    macos = app / "Contents/MacOS"
    resources = app / "Contents/Resources"
    macos.mkdir(parents=True)
    resources.mkdir(parents=True)
    executable = macos / "DesktopHost"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    (resources / "payload.bin").write_bytes((b"synthetic-vera-payload-" * 64)[:payload_bytes])
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "DesktopHost",
                "CFBundleIdentifier": "com.zsjh.workbench",
                "CFBundleName": "真实交互",
                "CFBundleDisplayName": "真实交互",
                "CFBundleShortVersionString": "1.2.3",
                "CFBundleVersion": "99",
                "CFBundlePackageType": "APPL",
            }
        )
    )
    subprocess.run(
        ["codesign", "--force", "--sign", "-", "--identifier", "com.zsjh.workbench", str(app)],
        check=True,
        capture_output=True,
    )
    return repo, app


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def _install_fast_hdiutil_shim(shim_dir: Path) -> None:
    """Provide a fast synthetic hdiutil shim for unit tests not exercising real disk images."""
    _write_executable(
        shim_dir / "hdiutil",
        """#!/bin/sh
cmd="$1"
shift
last=""
for arg in "$@"; do
  last="$arg"
done
if [ "$cmd" = "create" ]; then
  printf 'synthetic-dmg-bytes\\n' > "$last"
  exit 0
fi
if [ "$cmd" = "verify" ]; then
  [ -f "$last" ]
  exit $?
fi
exec /usr/bin/hdiutil "$cmd" "$@"
""",
    )


@unittest.skipUnless(sys.platform == "darwin", "macOS packaging tools required")
class PackageDistributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._fixture_tmp = TemporaryDirectory(prefix="vera-pkg-template-")
        cls._template_root = Path(cls._fixture_tmp.name).resolve()
        cls.template_repo, cls.signed_app = _create_synthetic_repo(cls._template_root)

    @classmethod
    def tearDownClass(cls):
        cls._fixture_tmp.cleanup()

    def _clone_repo(self, root: Path) -> Path:
        repo = root / "repo"
        shutil.copytree(self.template_repo, repo)
        return repo

    def test_parallel_cow_packaging_output_parity_and_signatures(self):
        with TemporaryDirectory(prefix="vera-pkg-parity-") as tmp:
            root = Path(tmp).resolve()
            repo = self._clone_repo(root)
            app = self.signed_app
            out_dir = root / "out"
            env = {**os.environ, "ZSJH_BUILD_PYTHON": sys.executable}
            env.pop("VERA_PRIVATE_TERMS_FILE", None)

            completed = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_dir)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + "\n" + completed.stderr)

            prefix = "Vera-1.2.3-build99-apple-silicon"
            dmg = out_dir / f"{prefix}.dmg"
            archive = out_dir / f"{prefix}.zip"
            sums = out_dir / f"{prefix}.SHA256SUMS.txt"
            self.assertTrue(dmg.is_file())
            self.assertTrue(archive.is_file())
            self.assertTrue(sums.is_file())

            # Staging directory must be cleaned up after exit.
            self.assertEqual(list((repo / "native/build").glob("distribution-stage.*")), [])

            # Checksum file matches exact two-line shasum -a 256 format.
            expected_lines = [
                f"{_sha256(dmg)}  {dmg.name}",
                f"{_sha256(archive)}  {archive.name}",
            ]
            self.assertEqual(sums.read_text(encoding="utf-8").splitlines(), expected_lines)

            # Last two stdout lines report the created DMG and ZIP paths.
            stdout_lines = [line for line in completed.stdout.splitlines() if line.strip()]
            self.assertEqual(stdout_lines[-2:], [str(dmg), str(archive)])

            # Extract ZIP and verify bundle structure, symlink, and signature integrity.
            extracted = root / "extracted"
            extracted.mkdir()
            subprocess.run(["ditto", "-x", "-k", str(archive), str(extracted)], check=True)
            self.assertEqual(
                {entry.name for entry in extracted.iterdir()},
                {"真实交互.app", "安装与首次使用.md", "Applications"},
            )
            self.assertTrue((extracted / "Applications").is_symlink())
            self.assertEqual(os.readlink(extracted / "Applications"), "/Applications")
            subprocess.run(
                ["codesign", "--verify", "--deep", "--strict", str(extracted / "真实交互.app")],
                check=True,
                capture_output=True,
            )

            # Mount DMG read-only and verify identical contents and signature.
            mount_dir = root / "dmg-mount"
            mount_dir.mkdir()
            mounted = False
            try:
                subprocess.run(
                    [
                        "hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen",
                        "-mountpoint", str(mount_dir), str(dmg),
                    ],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                visible = {entry.name for entry in mount_dir.iterdir() if not entry.name.startswith(".")}
                self.assertEqual(visible, {"真实交互.app", "安装与首次使用.md", "Applications"})
                subprocess.run(
                    ["codesign", "--verify", "--deep", "--strict", str(mount_dir / "真实交互.app")],
                    check=True,
                    capture_output=True,
                )
            finally:
                if mounted:
                    subprocess.run(["hdiutil", "detach", "-quiet", str(mount_dir)], check=False)

            # Refusing to overwrite existing release outputs stays enforced (exit 65).
            rerun = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_dir)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(rerun.returncode, 65)

    def test_cow_copy_falls_back_to_ditto_when_clone_unsupported(self):
        with TemporaryDirectory(prefix="vera-pkg-fallback-") as tmp:
            root = Path(tmp).resolve()
            repo = self._clone_repo(root)
            app = self.signed_app
            out_dir = root / "out"
            shim_dir = root / "shims"
            shim_dir.mkdir()
            log_file = root / "shim.log"

            _install_fast_hdiutil_shim(shim_dir)
            _write_executable(
                shim_dir / "cp",
                f"""#!/bin/sh
if [ "$1" = "-cRp" ]; then
  echo "cp-cow-rejected" >> "{log_file}"
  exit 1
fi
exec /bin/cp "$@"
""",
            )
            _write_executable(
                shim_dir / "ditto",
                f"""#!/bin/sh
echo "ditto:$*" >> "{log_file}"
exec /usr/bin/ditto "$@"
""",
            )

            env = {
                **os.environ,
                "PATH": f"{shim_dir}:{os.environ['PATH']}",
                "ZSJH_BUILD_PYTHON": sys.executable,
            }
            env.pop("VERA_PRIVATE_TERMS_FILE", None)

            completed = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_dir)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + "\n" + completed.stderr)
            log_lines = log_file.read_text(encoding="utf-8").splitlines()
            self.assertIn("cp-cow-rejected", log_lines)
            self.assertTrue(any("真实交互.app" in line for line in log_lines if line.startswith("ditto:")))
            self.assertTrue((out_dir / "Vera-1.2.3-build99-apple-silicon.SHA256SUMS.txt").is_file())

    def test_stage_privacy_scan_skips_redundant_app_and_still_catches_guide_leaks(self):
        with TemporaryDirectory(prefix="vera-pkg-privacy-") as tmp:
            root = Path(tmp).resolve()
            repo = self._clone_repo(root)
            app = self.signed_app
            shim_dir = root / "shims"
            shim_dir.mkdir()
            _install_fast_hdiutil_shim(shim_dir)
            log_file = root / "privacy-calls.jsonl"
            wrapper = root / "python-wrapper.sh"
            _write_executable(
                wrapper,
                f"""#!/bin/sh
"{sys.executable}" -c 'import json, sys; open(sys.argv[1], "a").write(json.dumps(sys.argv[2:]) + "\\n")' "{log_file}" "$@"
exec "{sys.executable}" "$@"
""",
            )

            base_env = {
                **os.environ,
                "PATH": f"{shim_dir}:{os.environ['PATH']}",
                "ZSJH_BUILD_PYTHON": str(wrapper),
            }
            base_env.pop("VERA_PRIVATE_TERMS_FILE", None)

            # Default mode: scans source+app once, stage-extras once, and final archive once.
            out_default = root / "out-default"
            res_default = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_default)],
                capture_output=True,
                text=True,
                env=base_env,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stdout + "\n" + res_default.stderr)
            default_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(default_calls), 3)
            self.assertTrue(any("--source-root" in call and "--app" in call for call in default_calls))
            self.assertTrue(any("--app" in call and any("stage-extras" in arg for arg in call) for call in default_calls))
            self.assertFalse(any("--app" in call and any(arg.endswith("stage/真实交互.app") for arg in call) for call in default_calls))
            self.assertTrue(any("--archive" in call for call in default_calls))

            # Opt-in VERA_DOUBLE_SCAN_STAGE=1 re-scans the staged .app bundle too.
            log_file.unlink()
            out_double = root / "out-double"
            res_double = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_double)],
                capture_output=True,
                text=True,
                env={**base_env, "VERA_DOUBLE_SCAN_STAGE": "1"},
            )
            self.assertEqual(res_double.returncode, 0, res_double.stdout + "\n" + res_double.stderr)
            double_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(double_calls), 4)
            self.assertTrue(any("--app" in call and any(arg.endswith("stage/真实交互.app") for arg in call) for call in double_calls))

            # Uncommitted private term in DISTRIBUTION.md is still rejected before packaging.
            marker = "synthetic-" + "private-" + "sentinel"
            terms_file = root / "private-terms.txt"
            terms_file.write_text(marker + "\n", encoding="utf-8")
            (repo / "native/DISTRIBUTION.md").write_text(f"Synthetic guide {marker}\n", encoding="utf-8")
            out_leak = root / "out-leak"
            res_leak = subprocess.run(
                ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_leak)],
                capture_output=True,
                text=True,
                env={**base_env, "VERA_PRIVATE_TERMS_FILE": str(terms_file)},
            )
            self.assertNotEqual(res_leak.returncode, 0)
            self.assertFalse((out_leak / "Vera-1.2.3-build99-apple-silicon.SHA256SUMS.txt").exists())

    def test_parallel_failure_propagation_for_dmg_and_zip_branches(self):
        for failing_branch in ("dmg", "zip"):
            with self.subTest(failing_branch=failing_branch):
                with TemporaryDirectory(prefix=f"vera-pkg-fail-{failing_branch}-") as tmp:
                    root = Path(tmp).resolve()
                    repo = self._clone_repo(root)
                    app = self.signed_app
                    out_dir = root / "out"
                    shim_dir = root / "shims"
                    shim_dir.mkdir()

                    if failing_branch == "dmg":
                        _write_executable(
                            shim_dir / "hdiutil",
                            "#!/bin/sh\necho 'simulated hdiutil failure' >&2\nexit 42\n",
                        )
                    else:
                        _install_fast_hdiutil_shim(shim_dir)
                        _write_executable(
                            shim_dir / "ditto",
                            "#!/bin/sh\nif [ \"$1\" = \"-c\" ]; then\n  echo 'simulated ditto zip failure' >&2\n  exit 43\nfi\nexec /usr/bin/ditto \"$@\"\n",
                        )

                    env = {
                        **os.environ,
                        "PATH": f"{shim_dir}:{os.environ['PATH']}",
                        "ZSJH_BUILD_PYTHON": sys.executable,
                    }
                    env.pop("VERA_PRIVATE_TERMS_FILE", None)

                    completed = subprocess.run(
                        ["/bin/zsh", str(repo / "native/scripts/package-distribution.sh"), str(app), str(out_dir)],
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    expected_rc = 42 if failing_branch == "dmg" else 43
                    self.assertEqual(completed.returncode, expected_rc, completed.stderr)
                    self.assertFalse((out_dir / "Vera-1.2.3-build99-apple-silicon.SHA256SUMS.txt").exists())
                    self.assertEqual(list((repo / "native/build").glob("distribution-stage.*")), [])


if __name__ == "__main__":
    unittest.main()
