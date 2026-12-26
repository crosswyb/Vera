"""Regression cases for stale input and output hits in incremental builds."""

import os
from pathlib import Path
import shutil
import tempfile
import unittest

from tools.build_fingerprint import fingerprint


class BuildFingerprintTests(unittest.TestCase):
    def test_removed_source_and_equal_size_replacement_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "src"
            source.mkdir()
            revision = source / "BACKEND_REVISION"
            revision.write_text("a" * 40)
            initial = fingerprint([source])
            timestamp = revision.stat().st_mtime_ns
            revision.write_text("b" * 40)
            os.utime(revision, ns=(timestamp, timestamp))
            self.assertNotEqual(initial, fingerprint([source]))
            previous = fingerprint([source])
            revision.unlink()
            self.assertNotEqual(previous, fingerprint([source]))

    def test_staging_matches_after_clone_and_detects_retargeted_links(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "input"
            source.mkdir()
            (source / "data").write_bytes(b"example")
            (source / "alias").symlink_to("data")
            clone = shutil.copytree(source, Path(scratch) / "copy", symlinks=True)
            (clone / ".DS_Store").touch()
            self.assertNotEqual(fingerprint([source]), fingerprint([clone]))
            self.assertEqual(fingerprint([source]), fingerprint([clone], ignore_ds_store=True))
            (clone / "alias").unlink()
            (clone / "alias").symlink_to("other")
            self.assertNotEqual(fingerprint([source]), fingerprint([clone], ignore_ds_store=True))
