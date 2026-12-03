import unittest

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
