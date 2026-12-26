"""Offline QA packaging invariants; no actual meeting, system permission or release identity is used."""
from pathlib import Path
import os
import shutil
import secrets
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
import build_speaker_qa_app as qa_builder
from build_speaker_qa_app import (
    ROOT_MARKER,
    build_native_products,
    build_workspace,
    check_root,
    clean_env,
    copy_file_cow,
    copy_tree_cow,
    private_write,
    qa_cache_root,
    verify_model,
    verify_enrollment,
    verify_cases,
    PINNED_ENROLLMENT,
)


@unittest.skipUnless(sys.platform=="darwin","QA workspace uses the macOS canonical /private/tmp")
class QARootTests(unittest.TestCase):
    def make(self):
        root=Path("/private/tmp")/("vera-speaker-app-qa-"+secrets.token_hex(12))
        root.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree,root)
        for n in ["state","meetings","home","tmp"]: (root/n).mkdir(mode=0o700)
        private_write(root/ROOT_MARKER,"f"*40+"\n")
        return root

    def test_only_owned_isolated_root_with_fixed_hash_and_private_children(self):
        root=self.make()
        self.assertEqual(check_root(root),"f"*40)
        with self.assertRaises(ValueError): check_root(Path("/tmp")/root.name)
        (root/ROOT_MARKER).chmod(0o644)
        with self.assertRaises(ValueError): check_root(root)

    def test_model_rejects_an_empty_directory_or_an_unrelated_file(self):
        root=self.make(); model=root/"tmp"/"empty.mlmodelc"; model.mkdir(mode=0o700)
        with self.assertRaises(ValueError): verify_model(model)
        (model/"text").write_text("unrelated")
        with self.assertRaises(ValueError): verify_model(model)

    def test_dependencies_are_outside_native_tree_and_marker_is_exact(self):
        root=self.make()
        self.assertEqual(build_workspace(root).parent,root.parent)
        self.assertNotEqual(build_workspace(root),root)
        (root / ROOT_MARKER).write_bytes(b"b"*40)
        with self.assertRaises(ValueError): build_workspace(root)

    def test_enrollment_graphs_are_both_pinned_and_never_accept_a_symlink(self):
        root=self.make(); staging=root/"tmp"/"pinned-enrollment";staging.mkdir(mode=0o700)
        self.assertEqual(sorted(PINNED_ENROLLMENT),["Embedding.mlmodelc","FBank.mlmodelc"])
        self.assertEqual([len(p) for p in PINNED_ENROLLMENT.values()],[5,5])
        with self.assertRaises(ValueError):verify_enrollment(staging,copied=True)
        for part in PINNED_ENROLLMENT:(staging/part).mkdir(mode=0o700)
        (staging/"FBank.mlmodelc"/"metadata.json").symlink_to(root/ROOT_MARKER)
        with self.assertRaises(ValueError):verify_enrollment(staging,copied=True)

    def test_a_third_archive_fixture_is_specific_to_explicit_match_builds(self):
        base={"cases":{"archived":"a","review":"r"}}; verify_cases(base,False)
        with self.assertRaises(ValueError):verify_cases(base,True)
        other={"cases":dict(base["cases"],match_query="b"),"match_query":{"same":"b:one","other":"b:two"}}
        verify_cases(other,True)
        with self.assertRaises(ValueError):verify_cases(other,False)
        with self.assertRaises(ValueError):verify_cases({**other,"match_query":{"same":"one","other":"one"}},True)

    def test_new_configuration_disallows_environment_overrides(self):
        root=self.make()
        with patch.dict(os.environ,{"VERA_WORKBENCH_STATE_DIR":"/production","EXTERNAL_PROVIDER_TOKEN":"unsafe-test-only"}):
            env=clean_env(root)
        self.assertNotIn("EXTERNAL_PROVIDER_TOKEN",env)
        self.assertEqual(env["VERA_WORKBENCH_STATE_DIR"],str(root/"state"))
        self.assertEqual(env["VERA_WORKBENCH_OUTPUT_ROOT"],str(root/"meetings"))
        self.assertEqual(env["HOME"],str(root/"home"))
        (root/"state/workbench.env").touch()
        with self.assertRaises(ValueError): check_root(root)


    def test_fixture_directory_regex_matches_builder_and_rejects_underscores(self):
        import speaker_qa_fixture
        self.assertIsNotNone(speaker_qa_fixture.RUN_DIR.fullmatch("vera-speaker-app-qa-abcde12345"))
        self.assertIsNone(speaker_qa_fixture.RUN_DIR.fullmatch("vera-speaker-app-qa-bad_name"))

    def test_copy_file_cow_preserves_private_mode_single_link_and_fallback(self):
        with TemporaryDirectory(prefix="vera-qa-cow-file-") as tmp:
            base = Path(tmp).resolve()
            src = base / "source.bin"
            src.write_bytes(b"synthetic-model-weights" * 512)
            src.chmod(0o644)

            dst_cow = base / "dst-cow.bin"
            method = copy_file_cow(src, dst_cow, mode=0o600)
            self.assertIn(method, {"cow", "copyfile"})
            self.assertEqual(dst_cow.read_bytes(), src.read_bytes())
            st = dst_cow.lstat()
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            self.assertEqual(st.st_nlink, 1)

            dst_fallback = base / "dst-fallback.bin"
            failed = subprocess.CompletedProcess(["/bin/cp", "-c"], 1)
            with patch.object(qa_builder.subprocess, "run", return_value=failed):
                fallback_method = copy_file_cow(src, dst_fallback, mode=0o600)
            self.assertEqual(fallback_method, "copyfile")
            self.assertEqual(dst_fallback.read_bytes(), src.read_bytes())
            self.assertEqual(stat.S_IMODE(dst_fallback.lstat().st_mode), 0o600)

    def test_copy_tree_cow_falls_back_to_ditto_and_enforces_modes(self):
        with TemporaryDirectory(prefix="vera-qa-cow-tree-") as tmp:
            base = Path(tmp).resolve()
            src = base / "tree"
            (src / "sub").mkdir(parents=True)
            (src / "sub/item.dat").write_bytes(b"synthetic-tree-payload")
            (src / "sub/item.dat").chmod(0o644)

            dst_cow = base / "dst-cow"
            method = copy_tree_cow(src, dst_cow, dir_mode=0o700, file_mode=0o600)
            self.assertIn(method, {"cow", "ditto", "copytree"})
            self.assertEqual((dst_cow / "sub/item.dat").read_bytes(), b"synthetic-tree-payload")
            self.assertEqual(stat.S_IMODE(dst_cow.lstat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((dst_cow / "sub/item.dat").lstat().st_mode), 0o600)

            dst_ditto = base / "dst-ditto"
            real_run = subprocess.run

            def reject_cow_only(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/bin/cp" and "-cRp" in cmd:
                    return subprocess.CompletedProcess(cmd, 1)
                return real_run(cmd, *args, **kwargs)

            with patch.object(qa_builder.subprocess, "run", side_effect=reject_cow_only):
                fallback_method = copy_tree_cow(src, dst_ditto, dir_mode=0o700, file_mode=0o600)
            self.assertEqual(fallback_method, "ditto")
            self.assertEqual((dst_ditto / "sub/item.dat").read_bytes(), b"synthetic-tree-payload")
            self.assertEqual(stat.S_IMODE((dst_ditto / "sub/item.dat").lstat().st_mode), 0o600)

    def test_qa_cache_root_respects_env_and_clean_escape_hatches(self):
        with TemporaryDirectory(prefix="vera-qa-cache-root-") as tmp:
            origin = Path(tmp).resolve()
            (origin / "native").mkdir()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VERA_NO_QA_CACHE", None)
                cache_dir = qa_cache_root(origin)
                self.assertEqual(cache_dir, origin / "native/.build/qa-app-scratch")
                self.assertEqual(stat.S_IMODE(cache_dir.lstat().st_mode), 0o700)

                stale = cache_dir / "stale-marker"
                stale.write_text("stale", encoding="utf-8")
                cleaned = qa_cache_root(origin, clean=True)
                self.assertEqual(cleaned, cache_dir)
                self.assertFalse(stale.exists())

                self.assertIsNone(qa_cache_root(origin, use_cache=False))

            with patch.dict(os.environ, {"VERA_NO_QA_CACHE": "1"}):
                self.assertIsNone(qa_cache_root(origin))

    def test_build_native_products_caches_reuses_and_invalidates_safely(self):
        with TemporaryDirectory(prefix="vera-qa-native-cache-") as tmp:
            base = Path(tmp).resolve()
            origin = base / "origin"
            (origin / "native").mkdir(parents=True)
            cache_root = qa_cache_root(origin)
            src = base / "src"
            (src / "native/Sources/DesktopHost").mkdir(parents=True)
            (src / "native/Package.swift").write_text("// synthetic package\n", encoding="utf-8")
            main_swift = src / "native/Sources/DesktopHost/main.swift"
            main_swift.write_text("let version = 1\n", encoding="utf-8")
            build_root = base / "build-root"
            build_root.mkdir(mode=0o700)

            swift_build_calls = []

            def fake_run(*args, capture=False, **kwargs):
                cmd = [str(a) for a in args]
                if cmd == ["/usr/bin/swift", "--version"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="Swift version 6.2 synthetic\n")
                if cmd[:2] == ["/usr/bin/swift", "build"]:
                    scratch = Path(cmd[cmd.index("--scratch-path") + 1])
                    bin_dir = scratch / "release"
                    if "--show-bin-path" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout=str(bin_dir) + "\n")
                    swift_build_calls.append(cmd)
                    bin_dir.mkdir(parents=True, exist_ok=True)
                    product = cmd[cmd.index("--product") + 1]
                    out_bin = bin_dir / product
                    out_bin.write_bytes(f"binary-{product}-{len(swift_build_calls)}".encode("utf-8"))
                    out_bin.chmod(0o700)
                    return subprocess.CompletedProcess(cmd, 0, stdout="")
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch.object(qa_builder, "run", side_effect=fake_run):
                # 1. Cold build compiles once and stores verified binary in cache.
                built1, hit1 = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertFalse(hit1)
                self.assertEqual(len(swift_build_calls), 1)
                scratch1 = swift_build_calls[0][swift_build_calls[0].index("--scratch-path") + 1]
                self.assertTrue(scratch1.startswith(str(cache_root / "scratch") + "/"))

                # 2. Second build with same sources & defines hits cache with zero swift invocations.
                built2, hit2 = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertTrue(hit2)
                self.assertEqual(len(swift_build_calls), 1)
                self.assertEqual(built2["DesktopHost"].read_bytes(), built1["DesktopHost"].read_bytes())

                # 3. Adding a compile define misses cache and uses a distinct scratch profile directory.
                _, hit3 = build_native_products(
                    src, build_root, ["VERA_SPEAKER_QA", "VERA_SPEAKER_VAULT_LAB"], False, cache_root=cache_root
                )
                self.assertFalse(hit3)
                self.assertEqual(len(swift_build_calls), 2)
                scratch3 = swift_build_calls[1][swift_build_calls[1].index("--scratch-path") + 1]
                self.assertNotEqual(scratch1, scratch3)

                # 4. Modifying a Swift source file invalidates the binary cache.
                main_swift.write_text("let version = 2\n", encoding="utf-8")
                _, hit4 = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertFalse(hit4)
                self.assertEqual(len(swift_build_calls), 3)

                # 5. Tampering with a cached binary fails SHA verification, rebuilds, and repairs cache.
                built5_cached, hit5_before = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertTrue(hit5_before)
                built5_cached["DesktopHost"].write_bytes(b"corrupted-binary")
                _, hit5_after = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertFalse(hit5_after)
                self.assertEqual(len(swift_build_calls), 4)
                _, hit5_repaired = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=cache_root)
                self.assertTrue(hit5_repaired)
                self.assertEqual(len(swift_build_calls), 4)

                # 6. Disabling cache uses ephemeral build_root/swift-build.
                _, hit6 = build_native_products(src, build_root, ["VERA_SPEAKER_QA"], False, cache_root=None)
                self.assertFalse(hit6)
                self.assertEqual(len(swift_build_calls), 5)
                scratch6 = swift_build_calls[4][swift_build_calls[4].index("--scratch-path") + 1]
                self.assertEqual(scratch6, str(build_root / "swift-build"))


if __name__=="__main__": unittest.main()
