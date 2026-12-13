"""Read-only dossier navigation over synthetic transcripts, without any model."""
import tempfile
import unittest
from pathlib import Path

from live_api import create_app


class QuestionEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = create_app(root / "state.sqlite", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_SETTINGS_PATH": root / "settings.json",
        })
        self.client = app.test_client()
        self.store = app.extensions["workbench"].store
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.headers = {"Authorization": "Bearer fixture-owner-0"}
        self.base = "/live/v2/meetings"
        self.mid = self.post(self.base, {"title": "合成评审", "data_scope": "synthetic"})["id"]
        self.meeting = self.base + "/" + self.mid
        self.post(self.meeting + "/utterances", {"segment_id": "a", "text": "确认 64 个名额。"})
        principal = self.store.authenticate("fixture-owner-0")
        segment = app.extensions["workbench"].snapshot(principal, self.mid)["segments"][0]
        self.sid = segment["segment_id"]
        ref = {"segment_id": self.sid, "revision": segment["revision"]}
        q = self.post(self.meeting + "/questions", {"title": "合成名额？", "source_refs": [ref]})
        self.qid = q["id"]
        self.path = self.meeting + "/questions/" + self.qid + "/evidence"
        self.update("wb_question", self.qid, state="completed", result={
            "meeting_evidence": [{**ref, "quote": "64 个"}], "sources": []})
        self.read = {**ref, "version": q["version"], "generation": q["generation"], "state": "completed",
                     "transcript_epoch": 0, "kind": "meeting_evidence", "index": 0}

    def post(self, path, data):
        result = self.client.post(path, headers=self.headers, json=data)
        self.assertLess(result.status_code, 300, result.get_json())
        return result.get_json()

    def update(self, kind, key, **fields):
        with self.store.transaction() as db:
            item = self.store._get(db, kind, key)
            self.store._put(db, kind, key, {**item, **fields})

    def reject(self, **fields):
        response = self.client.post(self.path, headers=self.headers, json={**self.read, **fields})
        self.assertIn(response.status_code, {400, 404, 409, 422})
        self.assertNotIn("确认 64", str(response.get_json()))

    def test_reader_returns_only_verified_segment_and_optional_verbatim_quote(self):
        response = self.client.post(self.path, headers=self.headers, json=self.read)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.get_json(), {
            **self.read, "text": "确认 64 个名额。", "quote": "64 个", "question_id": self.qid, "meeting_id": self.mid})
        source = self.post(self.path, {**self.read, "kind": "source_refs"})
        self.assertIsNone(source["quote"])
        self.assertEqual(source["text"], "确认 64 个名额。")
        self.assertEqual(self.client.post(self.path, json=self.read).status_code, 401)

    def test_scope_versions_membership_and_retries(self):
        for k, v in (("generation", 2), ("version", 2), ("index", 1), ("revision", 2), ("kind", "sources"),
                     ("generation", True), ("transcript_epoch", 1), ("segment_id", "other"), ("state", "queued")):
            self.reject(**{k: v})
        other = self.post(self.base, {"title": "另一场", "data_scope": "synthetic"})["id"]
        response = self.client.post(self.path.replace(self.mid, other), headers=self.headers, json=self.read)
        self.assertEqual(response.status_code, 404)
        self.update("wb_question", self.qid, state="queued")
        self.reject(state="queued")
        self.update("wb_question", self.qid, state="completed", basis_stale=True)
        self.reject()
        self.reject(kind="source_refs")

    def test_missing_wrong_or_not_verbatim_reference_never_returns_transcript(self):
        for change in ({"quote": ""}, {"quote": "  "}, {"quote": "64个"}, {"quote": "６４ 个"},
                       {"quote": None}, {"revision": None}, {"meeting_id": "b"}, {"revision": True}):
            ref = {"segment_id": self.sid, "revision": 1, "quote": "64 个", **change}
            self.update("wb_question", self.qid, result={"meeting_evidence": [ref]})
            self.reject()

    def test_withdrawal_dispute_and_correction_even_if_question_snapshot_is_unchanged(self):
        for delta in ({"transcript_disputed": True}, {"type": "transcript.retracted"}, {"revision": 2},
                      {"meeting_id": "elsewhere"}, {"segment_id": "elsewhere"}):
            fields = {"transcript_disputed": False, "type": "transcript.final", "revision": 1, **delta}
            self.update("wb_segment", self.mid + ":" + self.sid, **fields)
            self.reject()
            self.reject(kind="source_refs")
