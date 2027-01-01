"""Cross-PR synthetic tests for deferred originals and managed reading versions."""

import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

from live.transcript_reading_archive import invalidate_reading, prepare_file
from tests import test_meeting_archive as archives
from tests import test_speaker_attribution as speakers
from tests import test_transcript_reading_archive as readings


class DeferredArchiveTests(unittest.TestCase):
    def setUp(self):
        self.qa = readings.TranscriptReadingArchiveTest()
        self.addCleanup(self.qa.doCleanups)
        self.qa.setUp()
        self.wb = self.qa.wb
        self.addCleanup(self.wb.store.close)

    def imported(self):
        mid = self.qa.new(kind="audio_file")
        self.qa.begin_import(mid)
        self.qa.event(mid, 1, source="file", epoch="import")
        self.qa.finish(mid)
        return mid, self.qa.folder(mid)

    def test_active_live_correction_does_not_enroll_a_read_time_archive(self):
        mid = self.qa.new()
        folder = self.qa.folder(mid)
        self.qa.event(mid, 1)
        self.qa.event(mid, 2, segment_id="s1", revision=2, text="录制中的修订。")
        with self.qa.no_new_dispatch():
            self.qa.get(self.qa.base(mid) + "/files/transcript", expected=404, headers=self.qa.member)
        self.assertFalse(list(folder.glob("0[23]-*.md")))
        self.assertTrue(self.qa.meeting(mid)["transcript_archive_pending"])

    def test_refused_original_never_returns_the_previous_saved_text(self):
        mid, folder = self.imported()
        other = self.qa.new()
        original = folder / "02-全量转录.md"
        before = original.read_bytes()
        self.qa.manual(mid, "尚未归档的新补记。")
        with self.wb.store.transaction() as db:
            duplicate = self.wb.store._get(db, "wb_meeting", other)
            previous = duplicate["directory"]
            duplicate["directory"] = folder.name
            self.wb._save(db, duplicate)
        with self.qa.no_new_dispatch():
            self.qa.get(self.qa.base(mid) + "/files/transcript", expected=409)
        self.assertEqual(original.read_bytes(), before)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            self.assertTrue(meeting["transcript_archive_pending"])
            self.assertEqual(meeting["audio_import"]["transcript_state"], "stale")
            self.assertEqual(meeting["base_files"]["transcript"]["state"], "stale")
            duplicate = self.wb.store._get(db, "wb_meeting", other)
            duplicate["directory"] = previous
            self.wb._save(db, duplicate)
        self.assertIn("尚未归档的新补记。", self.qa.get(self.qa.base(mid) + "/files/transcript")["content"])
        self.assertEqual(original.read_bytes(), before)

    def test_read_rechecks_a_new_note_after_original_commit(self):
        for endpoint in ("/files/transcript", "/transcript-reading"):
            with self.subTest(endpoint=endpoint):
                mid, folder = self.imported()
                self.qa.manual(mid, "补记甲。")
                publish = self.wb._publish_original_reading_refresh
                arrivals = []

                def interleave(*args, **kwargs):
                    if not arrivals:
                        arrivals.append(self.qa.manual(mid, "补记乙。"))
                    return publish(*args, **kwargs)

                with patch.object(self.wb, "_publish_original_reading_refresh", side_effect=interleave):
                    result = self.qa.get(self.qa.base(mid) + endpoint)
                self.assertEqual(len(arrivals), 1)
                content = result.get("content") or (folder / result["filename"]).read_text()
                self.assertIn("补记甲。", content)
                self.assertIn("补记乙。", content)

    def test_explicit_open_after_end_or_recovery_finishes_a_pending_import_reading(self):
        for step in ("end", "recover"):
            with self.subTest(step=step), patch("time.time", return_value=time.time()):
                mid, folder = self.imported()
                self.qa.manual(mid, "截止时的最后一句。")
                if step == "end":
                    self.qa.end(mid)
                else:
                    self.wb.recover(publish=False)
                    self.wb.recover()
                with self.qa.no_new_dispatch():
                    result = self.qa.get(self.qa.base(mid) + "/transcript-reading")
                self.assertIn("截止时的最后一句。", (folder / result["filename"]).read_text())
                self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 2)

    def test_open_during_import_sync_does_not_invalidate_the_writer(self):
        self.check_import_publication(peer_first=False)

    def test_import_writer_starting_after_peer_probe_does_not_skip_a_version(self):
        self.check_import_publication(peer_first=True)

    def check_import_publication(self, peer_first):
        mid, folder = self.imported()
        original, = folder.glob("*.html")
        before = original.read_bytes()
        self.qa.manual(mid, "新增的合成补记。")
        planned, start, staged, release = (threading.Event() for _ in range(4))
        prepare = self.wb._prepare_in_folder

        @contextmanager
        def hold_first(*args, **kwargs):
            first = not planned.is_set()
            if first:
                planned.set()
                self.assertTrue(start.wait(5))
            with prepare_file(*args, **kwargs) as file:
                if first:
                    staged.set()
                    self.assertTrue(release.wait(5))
                yield file

        def after_probe(*args, **kwargs):
            # A worker can claim the file between the peer's initial cleanup
            # check and its decision to reuse the persisted plan.
            if planned.is_set():
                start.set()
                self.assertTrue(staged.wait(5))
            return prepare(*args, **kwargs)

        with (self.qa.no_new_dispatch(), patch("time.time", return_value=time.time() + 10),
              patch("live.transcript_reading_archive.prepare_file", side_effect=hold_first),
              patch.object(self.wb, "_prepare_in_folder", side_effect=after_probe),
              ThreadPoolExecutor(1) as pool):
            job = pool.submit(self.wb.publish_due_transcript_readings)
            try:
                self.assertTrue(planned.wait(5))
                if not peer_first:
                    start.set()
                    self.assertTrue(staged.wait(5))
                self.qa.meeting(mid)  # Owner HTTP snapshot forces an import flush.
            finally:
                start.set()
                release.set()
                self.assertTrue(job.result(timeout=6))
        # Inspect before any other HTTP read or worker tick can repair the state.
        with self.wb.store.read_transaction() as db:
            reading = self.wb._read_reading_meeting(db, mid)["transcript_reading"]
        self.assertEqual(reading["state"], "ready")
        self.assertEqual(reading["last_saved"]["version"], 2)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(len(list(folder.glob("*.html"))), 2)
        self.assertIn("新增的合成补记。", (folder / reading["last_saved"]["filename"]).read_text())
        self.assertFalse(list(folder.glob(".zsjh-reading-*.tmp")))

    def test_due_worker_does_not_publish_through_a_newer_debounce_window(self):
        mid, folder = self.imported()
        self.qa.manual(mid, "到期前。")
        flush = self.wb._flush_pending_transcript_archive

        def edit_before_flush(*args, **kwargs):
            self.qa.manual(mid, "刚刚补充。")
            return flush(*args, **kwargs)

        now = time.time()
        with (patch("time.time", return_value=now + 10),
              patch.object(self.wb, "_flush_pending_transcript_archive", side_effect=edit_before_flush)):
            self.assertTrue(self.wb.publish_due_transcript_readings())
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 1)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 1)
        with patch("time.time", return_value=now + 20):
            self.assertTrue(self.wb.publish_due_transcript_readings())
        current = self.qa.get(self.qa.base(mid) + "/transcript-reading")
        self.assertIn("刚刚补充。", (folder / current["filename"]).read_text())


class LiveTailTests(unittest.TestCase):
    def test_interim_promoted_after_end_immediately_marks_the_completed_summary_stale(self):
        qa = archives.MeetingArchiveTest()
        self.addCleanup(qa.doCleanups)
        qa.setUp()
        self.addCleanup(qa.wb.store.close)
        wb = qa.wb
        wb.audio(qa.agent, qa.mid, qa.event())
        wb.audio(qa.agent, qa.mid, qa.event(kind="transcript.interim", seq=2, segment_id="s2", text="后来决定。"))
        wb.control(qa.owner, qa.mid, "end")
        work = wb.summary_work(qa.agent)
        wb.finish_summary(qa.agent, work, qa.result(work))
        wb.audio(qa.agent, qa.mid, qa.event(seq=3, segment_id="s2", revision=2, text="后来决定先别上线。"))
        meeting = wb.snapshot(qa.owner, qa.mid)["meeting"]
        self.assertTrue(meeting["transcript_archive_pending"])
        self.assertTrue(meeting["summary"]["basis_stale"])
        self.assertEqual(meeting["summary"]["result"], qa.result(work))


class NamedArchiveTests(unittest.TestCase):
    def setUp(self):
        self.qa = speakers.AttributionTest()
        self.addCleanup(self.qa.doCleanups)
        self.qa.setUp()
        self.wb = self.qa.wb
        self.named = self.wb.speaker_named_reading
        self.refs, self.route, self.reading = self.qa._archived_named_fixture()
        self.request = {"expected_authorization_version": 1}

    def test_revision_with_identical_html_rebinds_the_verified_original(self):
        before = self.reading.stat()
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.qa.mid)
            key = self.qa.mid + ":" + self.refs[0]["segment_id"]
            row = self.wb.store._get(db, "wb_segment", key)
            row["revision"] += 1
            self.wb.store._put(db, "wb_segment", key, row)
            invalidate_reading(m)
            m["transcript_archive_pending"] = True
            self.wb._save(db, m)
        with patch("time.time", return_value=m["ended_at"] + 16):
            self.wb.archive_meeting(self.qa.mid)
        self.assertTrue(os.path.samestat(self.reading.stat(), before))
        self.assertTrue(self.qa.call(self.route, self.request)["ready"])

    def test_ordinary_edit_preserving_size_and_mtime_invalidates_named_status(self):
        result = self.qa.call(self.route, self.request)
        info = self.reading.stat()
        original = self.reading.read_bytes()
        revised = original.replace(b"120", b"123", 1)
        self.assertNotEqual(revised, original)
        self.reading.write_bytes(revised)
        os.utime(self.reading, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertFalse(self.qa.call(self.route)["ready"])
        self.assertFalse((self.named.path / result["filename"]).exists())
        self.assertEqual(self.reading.read_bytes(), revised)

    def test_edit_after_anonymous_verification_cannot_be_adopted_as_the_baseline(self):
        verify = self.wb._reading_file_matches
        edits = []

        def edited(*args, **kwargs):
            verified = verify(*args, **kwargs)
            if verified and not edits:
                edits.append(self.reading.write_text("读后变更的本机副本。"))
            return verified

        with patch.object(self.wb, "_reading_file_matches", side_effect=edited):
            self.qa.call(self.route, self.request, status=409)
        self.assertEqual(len(edits), 1)
        self.assertFalse(list(self.named.path.glob("*.html")))
        self.assertFalse(self.qa.call(self.route)["ready"])

    def test_unchanged_manifest_reuses_fast_path_after_unrelated_person_update(self):
        self.qa.call(self.route, self.request)
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_speaker_evidence_person", "unlinked", {
                "project_id": "synthetic-other", "owner_id": "other", "state": "active", "version": 1,
            })
        with patch.object(self.named, "_snapshot", wraps=self.named._snapshot) as recompute:
            self.named.sweep(self.qa.mid)
            self.assertLessEqual(recompute.call_count, 1)
            recompute.reset_mock()
            self.assertTrue(self.qa.call(self.route)["ready"])
            recompute.assert_not_called()
