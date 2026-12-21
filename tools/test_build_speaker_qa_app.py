"""Offline QA packaging invariants; no actual meeting, system permission or release identity is used."""
from pathlib import Path
import os
import shutil
import secrets
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from build_speaker_qa_app import ROOT_MARKER, build_workspace, check_root, clean_env, private_write, verify_model, verify_enrollment, verify_cases, PINNED_ENROLLMENT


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


if __name__=="__main__": unittest.main()
