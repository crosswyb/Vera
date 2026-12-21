"""Offline QA packaging invariants; no actual meeting, system permission or release identity is used."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from build_speaker_qa_app import ROOT_MARKER, check_root, clean_env, private_write


@unittest.skipUnless(sys.platform=="darwin","QA workspace uses the macOS canonical /private/tmp")
class QARootTests(unittest.TestCase):
    def make(self):
        temp=tempfile.TemporaryDirectory(dir="/private/tmp",prefix="vera-speaker-app-qa-")
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        for n in ["state","meetings","home","tmp"]: (root/n).mkdir(mode=0o700)
        private_write(root/ROOT_MARKER,"f"*40+"\n")
        return root

    def test_only_owned_isolated_root_with_fixed_hash_and_private_children(self):
        root=self.make()
        self.assertEqual(check_root(root),"f"*40)
        with self.assertRaises(ValueError): check_root(Path("/tmp")/root.name)
        (root/ROOT_MARKER).chmod(0o644)
        with self.assertRaises(ValueError): check_root(root)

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


if __name__=="__main__": unittest.main()
