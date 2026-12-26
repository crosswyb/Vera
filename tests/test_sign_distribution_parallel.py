"""Offline unit tests for parallel leaf Mach-O signing in native/scripts/sign-distribution.py."""

import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("vera_sign_distribution", ROOT / "native/scripts/sign-distribution.py")
signer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signer)

MACH_O_ARM64_HEADER = bytes.fromhex("cffaedfe") + b"\x00" * 16


def _write_macho(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MACH_O_ARM64_HEADER)
    return path


def _build_synthetic_app(root: Path) -> Path:
    app = root / "真实交互.app"
    # Depth-6 leaves inside PyInstaller _internal/
    for idx in range(6):
        _write_macho(app / f"Contents/Resources/backend/_internal/pkg{idx}/ext{idx}.so")
    # Depth-5 leaf inside _internal/
    _write_macho(app / "Contents/Resources/backend/_internal/libpython3.12.dylib")
    # Depth-4 leaf backend executable
    _write_macho(app / "Contents/Resources/backend/zsjh-workbench-backend")
    # Nested .framework binary (must NOT be treated as parallel leaf)
    _write_macho(app / "Contents/Resources/backend/_internal/Example.framework/Versions/A/Example")
    # Nested helper .app executable & bundle
    _write_macho(app / "Contents/Resources/ZSJHAudioHelper.app/Contents/MacOS/AudioHelper")
    # Helpers binaries (must keep --preserve-metadata=identifier and sequential signing)
    _write_macho(app / "Contents/Helpers/SpeakerWorker")
    _write_macho(app / "Contents/Helpers/ZSJHQwenASR")
    # Main app executable
    _write_macho(app / "Contents/MacOS/DesktopHost")
    # Non-Mach-O resource & safe internal symlink
    readme = app / "Contents/Resources/LICENSE"
    readme.parent.mkdir(parents=True, exist_ok=True)
    readme.write_text("Synthetic license\n", encoding="utf-8")
    link = app / "Contents/Resources/backend/_internal/libpython.dylib"
    link.symlink_to("libpython3.12.dylib")
    return app


class SignDistributionParallelTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.app = _build_synthetic_app(self.root)
        self.entitlements = self.root / "Signing.entitlements"
        self.entitlements.write_text("<plist/>\n", encoding="utf-8")
        self.signing = [
            "codesign", "--force", "--sign", "Developer ID Application: Synthetic (SYNTH12345)",
            "--options", "runtime", "--timestamp",
        ]

    def test_strict_bottom_up_ordering_with_parallel_workers(self):
        events = []
        lock = threading.Lock()
        active_non_leaf = 0
        max_active_non_leaf = 0

        def fake_runner(cmd):
            nonlocal active_non_leaf, max_active_non_leaf
            target = Path(cmd[-1])
            is_leaf = target.is_file() and signer.is_leaf_mach_o(target, self.app)
            with lock:
                events.append(("start", target, list(cmd)))
                if not is_leaf:
                    active_non_leaf += 1
                    max_active_non_leaf = max(max_active_non_leaf, active_non_leaf)
            time.sleep(0.01)
            with lock:
                if not is_leaf:
                    active_non_leaf -= 1
                events.append(("end", target, list(cmd)))

        count = signer.sign_app_bundle(
            self.app, self.signing, self.entitlements, sign_workers=4, runner=fake_runner
        )
        self.assertEqual(count, 13)
        self.assertEqual(max_active_non_leaf, 1, "Non-leaf signing must stay strictly sequential")

        starts = {target: idx for idx, (kind, target, _) in enumerate(events) if kind == "start"}
        ends = {target: idx for idx, (kind, target, _) in enumerate(events) if kind == "end"}
        cmds = {target: cmd for kind, target, cmd in events if kind == "start"}

        depth6_leaves = [
            self.app / f"Contents/Resources/backend/_internal/pkg{idx}/ext{idx}.so" for idx in range(6)
        ]
        depth5_leaf = self.app / "Contents/Resources/backend/_internal/libpython3.12.dylib"
        depth4_leaf = self.app / "Contents/Resources/backend/zsjh-workbench-backend"
        framework_bin = self.app / "Contents/Resources/backend/_internal/Example.framework/Versions/A/Example"
        helper_exec = self.app / "Contents/Resources/ZSJHAudioHelper.app/Contents/MacOS/AudioHelper"
        helper_worker = self.app / "Contents/Helpers/SpeakerWorker"
        helper_qwen = self.app / "Contents/Helpers/ZSJHQwenASR"
        main_exec = self.app / "Contents/MacOS/DesktopHost"
        helper_app = self.app / "Contents/Resources/ZSJHAudioHelper.app"

        # Depth 6 leaves all complete before depth 5 starts; depth 5 completes before depth 4 starts.
        for leaf in depth6_leaves:
            self.assertLess(ends[leaf], starts[depth5_leaf])
        self.assertLess(ends[depth5_leaf], starts[depth4_leaf])

        # All leaves complete before any non-leaf Mach-O (framework / helper / nested app / main exec).
        for non_leaf in (framework_bin, helper_exec, helper_worker, helper_qwen, main_exec):
            self.assertLess(ends[depth4_leaf], starts[non_leaf])

        # Deeper non-leaf binaries complete before shallower ones; main executable precedes bundle signing.
        self.assertLess(ends[framework_bin], starts[helper_worker])
        self.assertLess(ends[helper_exec], starts[helper_worker])
        self.assertLess(ends[helper_worker], starts[main_exec])
        self.assertLess(ends[helper_qwen], starts[main_exec])

        # Nested .app bundle signs after all Mach-O binaries and before the enclosing main .app.
        self.assertLess(ends[main_exec], starts[helper_app])
        self.assertLess(ends[helper_app], starts[self.app])
        self.assertEqual(events[-1][1], self.app)

        # Verify --preserve-metadata=identifier applies strictly to Helpers binaries.
        self.assertIn("--preserve-metadata=identifier", cmds[helper_worker])
        self.assertIn("--preserve-metadata=identifier", cmds[helper_qwen])
        self.assertNotIn("--preserve-metadata=identifier", cmds[depth5_leaf])
        self.assertNotIn("--preserve-metadata=identifier", cmds[main_exec])

        # Verify --entitlements applies to nested .app and main .app bundles.
        self.assertIn("--entitlements", cmds[helper_app])
        self.assertIn("--entitlements", cmds[self.app])

    def test_leaf_signing_uses_worker_concurrency_up_to_cap(self):
        barrier = threading.Barrier(4, timeout=2.0)
        lock = threading.Lock()
        active = 0
        peak = 0
        barrier_hits = 0

        def fake_runner(cmd):
            nonlocal active, peak, barrier_hits
            target = Path(cmd[-1])
            is_depth6 = target.suffix == ".so"
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if is_depth6:
                    with lock:
                        should_wait = barrier_hits < 4
                        if should_wait:
                            barrier_hits += 1
                    if should_wait:
                        barrier.wait()
                time.sleep(0.01)
            finally:
                with lock:
                    active -= 1

        signer.sign_app_bundle(
            self.app, self.signing, self.entitlements, sign_workers=4, runner=fake_runner
        )
        self.assertEqual(peak, 4, f"Expected 4 concurrent leaf workers, observed peak={peak}")

        # Verify max_workers cap of 2 is strictly respected.
        active = 0
        peak = 0

        def capped_runner(cmd):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.015)
            finally:
                with lock:
                    active -= 1

        signer.sign_app_bundle(
            self.app, self.signing, self.entitlements, sign_workers=2, runner=capped_runner
        )
        self.assertEqual(peak, 2, f"Expected concurrency capped at 2, observed peak={peak}")

    def test_sign_workers_one_is_strictly_serial_and_target_identical(self):
        main_tid = threading.get_ident()
        serial_records = []
        parallel_records = []
        serial_threads = set()
        lock = threading.Lock()

        def serial_runner(cmd):
            serial_threads.add(threading.get_ident())
            serial_records.append((str(cmd[-1]), tuple(str(x) for x in cmd[:-1])))

        def parallel_runner(cmd):
            with lock:
                parallel_records.append((str(cmd[-1]), tuple(str(x) for x in cmd[:-1])))

        serial_count = signer.sign_app_bundle(
            self.app, self.signing, self.entitlements, sign_workers=1, runner=serial_runner
        )
        parallel_count = signer.sign_app_bundle(
            self.app, self.signing, self.entitlements, sign_workers=4, runner=parallel_runner
        )
        self.assertEqual(serial_threads, {main_tid})
        self.assertEqual(serial_count, parallel_count)
        self.assertEqual(set(serial_records), set(parallel_records))
        self.assertEqual(len(serial_records), len(parallel_records))

    def test_failure_propagates_and_blocks_enclosing_bundle_signing(self):
        failing_leaf = self.app / "Contents/Resources/backend/_internal/pkg2/ext2.so"
        signed_targets = []
        lock = threading.Lock()

        def failing_runner(cmd):
            target = Path(cmd[-1])
            with lock:
                signed_targets.append(target)
            if target == failing_leaf:
                raise subprocess.CalledProcessError(returncode=1, cmd=["codesign", "--sign", "SYNTH", str(target)])
            time.sleep(0.02)

        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            signer.sign_app_bundle(
                self.app, self.signing, self.entitlements, sign_workers=4, runner=failing_runner
            )
        self.assertEqual(ctx.exception.returncode, 1)
        # No shallower leaves, helpers, nested .app, or main .app may be signed after a leaf failure.
        for forbidden in (
            self.app / "Contents/Resources/backend/_internal/libpython3.12.dylib",
            self.app / "Contents/Helpers/SpeakerWorker",
            self.app / "Contents/MacOS/DesktopHost",
            self.app / "Contents/Resources/ZSJHAudioHelper.app",
            self.app,
        ):
            self.assertNotIn(forbidden, signed_targets)

    def test_external_symlink_rejected_before_any_signing(self):
        outside = self.root / "outside.bin"
        outside.write_bytes(MACH_O_ARM64_HEADER)
        bad_link = self.app / "Contents/Resources/backend/_internal/escape.dylib"
        bad_link.symlink_to(outside)

        called = []
        with self.assertRaisesRegex(RuntimeError, "external symlink"):
            signer.sign_app_bundle(
                self.app, self.signing, self.entitlements, sign_workers=4, runner=called.append
            )
        self.assertEqual(called, [])

    def test_positive_int_and_cli_sign_workers_validation(self):
        self.assertEqual(signer.positive_int("1"), 1)
        self.assertEqual(signer.positive_int("4"), 4)
        for bad in ("0", "-1", "-10"):
            with self.assertRaises(signer.argparse.ArgumentTypeError):
                signer.positive_int(bad)
        with patch.object(sys, "argv", [
            "sign-distribution.py", "--output-dir", str(self.root / "out"),
            "--identity", "SYNTH", "--notary-profile", "synth-profile", "--sign-workers", "0",
        ]), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                signer.main()
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
