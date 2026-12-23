import unittest

from live.recording_archive import identity
from live.store import LiveError
from live.transcript_relisten import claim_relisten, finish_relisten
from live.workbench_contracts import NewMeeting, TranscriptCorrection
from tests import test_workbench_audio_import as imports


class TranscriptRelistenTests(unittest.TestCase):
    old = "这个接口支持外部系统直接调用"
    revised = "这个接口不支持外部系统直接调用"

    def setUp(self):
        self.audio = imports.AudioImportTest()
        self.audio.setUp()
        self.addCleanup(self.audio.doCleanups)
        self.wb = self.audio.wb
        self.mid = self.audio.mid
        self.owner = self.audio.owner
        self.agent = self.audio.agent
        self.wb.business_memory.configure(self.owner, "local-fixture", True, learn_completed=True)

    def disputed(self, with_context=False):
        original = self.audio.saved_recording(self.old)
        self.sid = original["segments"][0]["segment_id"]
        self.audio.retranscription("first")
        self.audio.stage("first", self.old)
        if with_context:
            self.audio.stage("first", "确认当前接口的处理方式", n=2)
        self.audio.finish_attempt("first")
        if with_context:
            segments = self.wb.snapshot(self.owner, self.mid)["segments"]
            self.context = next(s for s in segments if s["segment_id"] != self.sid)
            self.manual(self.context["segment_id"], self.revised)
        self.audio.retranscription("second")
        self.audio.stage("second", self.revised)
        if with_context:
            self.audio.stage("second", self.revised, n=2)
        self.audio.finish_attempt("second")

    def manual(self, sid, text):
        current = self.wb.transcript_source(self.owner, self.mid, sid)
        return self.wb.correct_transcript(self.owner, self.mid, sid,
            TranscriptCorrection(expected_revision=current["revision"], text=text))

    def archived_source(self):
        original = self.audio.saved_recording(self.old)
        self.sid = original["segments"][0]["segment_id"]
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["input_kind"] = "live"
            seg = self.wb.store._get(db, "wb_segment", self.mid + ":" + self.sid)
            seg.update(capture_epoch="ep1", source="microphone")
            self.wb.store._put(db, "wb_segment", self.mid + ":" + self.sid, seg)
            rel = meeting["directory"]
            track = dict(id="ep1:microphone", epoch="ep1", source="microphone",
                         state="saved", path=rel + "/mic.caf", duration_ms=1500)
            meeting["recordings"] = [track]
            merged = self.wb.writer.path(rel + "/01-完整会议音频.m4a")
            merged.write_bytes(b"synthetic merge")
            meeting["merged_audio"] = dict(state="saved", path=rel + "/" + merged.name,
                epoch_count=1, alignment_warning=False, source_ids=["ep1:microphone", "ep1:system"],
                duration_ms=1450, identity=identity(merged))
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        return self.wb.writer.path(track["path"]), merged

    def test_listen_follows_archival_and_never_uses_a_replaced_merge(self):
        track, merged = self.archived_source()
        source = lambda: self.wb.transcript_source(self.owner, self.mid, self.sid)
        track.write_bytes(b"synthetic mic")
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["recordings"][0]["closed_identity"] = identity(track)
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertEqual(source()["recording_id"], "ep1:microphone")
        track.write_bytes(b"different capture")
        self.assertEqual(source()["recording_id"], "merged")
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            new_track = track.rename(track.with_suffix(".m4a"))
            meeting["recordings"][0].update(path=meeting["directory"] + "/mic.m4a",
                                             identity=identity(new_track), duration_ms=1470)
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertEqual(source()["recording_id"], "ep1:microphone")
        new_track.unlink()
        playback = source()
        self.assertEqual(playback["recording_id"], "merged")
        self.assertEqual(playback["playback_via"], "merged_audio")
        self.assertEqual(playback["source"], "microphone")
        self.assertEqual(playback["capture_epoch"], "ep1")
        merged.write_bytes(b"unrelated recording")
        self.assertIsNone(source()["recording_id"])
        merged.unlink()
        self.assertIn("录音", source()["audio_unavailable_reason"])

    def test_listen_refuses_unaligned_other_source_or_short_audio(self):
        self.archived_source()
        for change in [dict(epoch_count=2), dict(alignment_warning=True),
                       dict(identity=None),
                       dict(source_ids=["ep1:system"]), dict(duration_ms=1449),
                       dict(state="pending"), dict(path="../other.m4a")]:
            with self.subTest(change=change):
                with self.wb.store.transaction() as db:
                    meeting = self.wb.store._get(db, "wb_meeting", self.mid)
                    valid = meeting["merged_audio"].copy()
                    meeting["merged_audio"].update(change)
                    self.wb.store._put(db, "wb_meeting", self.mid, meeting)
                result = self.wb.transcript_source(self.owner, self.mid, self.sid)
                self.assertIsNone(result["recording_id"])
                self.assertTrue(result["audio_unavailable_reason"])
                with self.wb.store.transaction() as db:
                    meeting["merged_audio"] = valid
                    self.wb.store._put(db, "wb_meeting", self.mid, meeting)

    def test_import_closed_identity_and_legacy_digest_are_verified(self):
        original = self.audio.saved_recording(self.old)
        sid = original["segments"][0]["segment_id"]
        source = lambda: self.wb.transcript_source(self.owner, self.mid, sid)
        self.assertEqual(source()["recording_id"], "file-test:file")
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            track = meeting["recordings"][0]
            path = self.wb.writer.path(track["path"])
            self.assertEqual(track.pop("closed_identity", None), identity(path))
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertEqual(source()["recording_id"], "file-test:file")
        path.write_bytes(b"different import")
        self.assertIsNone(source()["recording_id"])

    def test_single_source_relisten_never_claims_merged_audio(self):
        self.disputed()
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            recording = meeting["recordings"].pop()
            meeting["merged_audio"] = {**recording, "epoch_count": 1, "source_ids": [recording["id"]]}
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertFalse(claim_relisten(self.wb, self.agent))

    def test_machine_agreement_alone_stays_disputed_and_is_not_retried(self):
        self.disputed()
        self.assertEqual(claim_relisten(self.wb, self.agent)["until_ms"], 3500)
        self.assertEqual(claim_relisten(self.wb, self.agent), {})
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, "wb_segment", self.mid + ":" + self.sid)
        result = finish_relisten(self.wb, self.agent, self.mid, row["relisten_attempt"]["lease"], self.old)
        self.assertFalse(result["resolved"])
        self.assertTrue(self.wb.transcript_source(self.owner, self.mid, self.sid)["transcript_disputed"])
        self.assertEqual(claim_relisten(self.wb, self.agent), {})

    def test_grounded_alternative_resolves_and_context_correction_reopens(self):
        self.disputed(with_context=True)
        job = claim_relisten(self.wb, self.agent)
        result = finish_relisten(self.wb, self.agent, self.mid, job["lease"], self.revised)
        self.assertTrue(result["resolved"])
        self.assertEqual(self.wb.transcript_source(self.owner, self.mid, self.sid)["text"], self.revised)
        self.manual(self.context["segment_id"], "另一个接口不支持外部系统直接调用")
        self.assertTrue(self.wb.transcript_source(self.owner, self.mid, self.sid)["transcript_disputed"])

    def test_active_meeting_preempts_and_manual_edit_beats_late_response(self):
        self.disputed()
        active = self.wb.create(self.owner, NewMeeting(title="临时会议"))
        self.assertEqual(claim_relisten(self.wb, self.agent), {})
        self.wb.control(self.owner, active["id"], "end")
        job = claim_relisten(self.wb, self.agent)
        self.manual(self.sid, "由人工确认的另一份原话")
        with self.assertRaises(LiveError):
            finish_relisten(self.wb, self.agent, self.mid, job["lease"], self.revised)

    def test_exclusion_blocks_claim_and_invalidates_dispatched_work(self):
        self.disputed(with_context=True)
        job = claim_relisten(self.wb, self.agent)
        self.wb.business_memory.exclude(self.owner, self.mid, True)
        self.assertEqual(claim_relisten(self.wb, self.agent), {})
        with self.assertRaises(LiveError):
            finish_relisten(self.wb, self.agent, self.mid, job["lease"], self.revised)

    def test_legacy_archived_m4a_and_reboot_dev_drift_stay_playable_until_tampered(self):
        original = self.audio.saved_recording(self.old)
        sid = original["segments"][0]["segment_id"]
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["input_kind"] = "live"
            meeting.pop("merged_audio", None)
            seg = self.wb.store._get(db, "wb_segment", self.mid + ":" + sid)
            seg.update(capture_epoch="ep-legacy", source="microphone")
            self.wb.store._put(db, "wb_segment", self.mid + ":" + sid, seg)
            rel = meeting["directory"]
            m4a_rel = rel + "/01-原始音频-microphone-ep-legacy.m4a"
            m4a_path = self.wb.writer.path(m4a_rel)
            payload = b"synthetic-legacy-archived-m4a-payload"
            m4a_path.write_bytes(payload)
            st = m4a_path.lstat()
            meeting["recordings"] = [{
                "id": "ep-legacy:microphone",
                "epoch": "ep-legacy",
                "source": "microphone",
                "state": "saved",
                "archive_state": "saved",
                "path": m4a_rel,
                "bytes": len(payload),
                "duration_ms": 5000,
                # Pre-2026-12-22 closed_identity belonged to the deleted raw .caf on an earlier boot st_dev.
                "closed_identity": [st.st_dev ^ 3, 999999, len(payload) * 20, 12345],
            }]
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)

        source = lambda: self.wb.transcript_source(self.owner, self.mid, sid)
        res = source()
        self.assertEqual(res["recording_id"], "ep-legacy:microphone")
        self.assertTrue(res.get("playback_identity"))

        # Replacing the legacy .m4a with different byte length fails closed.
        m4a_path.write_bytes(payload + b"-tampered")
        self.assertIsNone(source()["recording_id"])

        # Modern identity with shifted st_dev (APFS reboot) remains playable, while inode/mtime change rejects.
        m4a_path.write_bytes(payload)
        cur = identity(m4a_path)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["recordings"][0]["identity"] = [cur[0] ^ 2, cur[1], cur[2], cur[3]]
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertEqual(source()["recording_id"], "ep-legacy:microphone")
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["recordings"][0]["identity"] = [cur[0], cur[1] + 1, cur[2], cur[3]]
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
        self.assertIsNone(source()["recording_id"])
