"""Regression checks for the staged, synthetic-only speaker surface."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from live_api import create_app


class AttributionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.app = create_app(folder / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
            "WORKBENCH_SPEAKER_TEST_TOKEN": "synthetic-speaker-host-token",
            "WORKBENCH_SPEECH_TOKEN": "synthetic-other-audio-token",
            "WORKBENCH_ROOT": folder / "meetings",
            "WORKBENCH_SETTINGS_PATH": folder / "providers.json",
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
        })
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        actors = self.wb.store.seed(fixture=True)["members"]
        self.owner, self.agent, self.member = [
            {"Authorization": "Bearer " + actor["token"]} for actor in (actors[0], actors[-1], actors[1])]
        self.native = {**self.agent, "X-Vera-Speaker-Token": "synthetic-speaker-host-token"}
        self.speech = {**self.agent, "X-ZSJH-Speech-Token": "synthetic-other-audio-token"}
        self.client = self.app.test_client()
        meeting = self.call("/live/v2/meetings", {"title":"合成发言人", "data_scope":"synthetic", "permissions":{}},
                            status=201)
        self.mid = meeting["id"]
        self.base = "/live/v2/meetings/" + self.mid
        self.route = self.base + "/speaker-attribution/"
        self.internal = "/internal" + self.route

    def call(self, url, data=None, *, headers=None, status=200):
        headers = self.owner if headers is None else headers
        response = self.client.get(url, headers=headers) if data is None else self.client.post(url, json=data, headers=headers)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def enable(self, expected=0, enabled=True, *, status=200):
        return self.call(self.route + "permissions", {"expected_version": expected, "enabled": enabled}, status=status)

    def start(self, *, epoch="track", sources=("microphone",)):
        self.call("/internal" + self.base + "/recordings",
                  {"recording_id":epoch, "sources":list(sources), "settings_revision":self.wb.provider_settings.current.revision},
                  headers=self.speech)

    def session(self, scope=None, *, headers=None, status=200):
        return self.call(self.internal + "session", scope or self.scope(),
                         headers=self.native if headers is None else headers, status=status)

    def scope(self, source="microphone", epoch="track", version=1):
        return {"source":source,"capture_epoch":epoch,"stream_id":f"{source}-{epoch}",
                "authorization_version":version}

    def event(self, source="microphone", *, epoch="track", start=0, end=1000, seq=1, rev=1, state="final"):
        payload = {**self.scope(source, epoch), "meeting_id":self.mid,"seq":seq,"audio_start_ms":start,"audio_end_ms":end,
                   "type":"transcript."+state,"occurred_at":"2026-12-21T09:00:00Z", "segment_id":"s", "revision":rev,
                   "text":"原话不是 120 万元，是 12 万元。"}
        payload.pop("authorization_version")
        if state == "retracted":
            payload.pop("text")
        event = self.call("/internal"+self.base+"/audio-events", payload, headers=self.agent)
        return {"segment_id":f"{epoch}:{source}-{epoch}:s","revision":rev}, event

    def window(self, lease, scope=None, *, n=1, end=1000, start=0, ranges=None, status=200, **extra):
        payload = {**(scope or self.scope()), "lease":lease, "window_number":n, "start_ms":start, "end_ms":end,
                   "intervals":ranges if ranges is not None else
                   [{"quality":"speech","anonymous_group":"g1","start_ms":start,"end_ms":end}], **extra}
        return self.call(self.internal+"window", payload, headers=self.native, status=status)

    def view(self, *refs, headers=None, status=200):
        return self.call(self.route + "view", {"refs":list(refs)}, headers=headers, status=status)

    def test_no_models_default_off_and_no_acoustic_fields_or_raw_utterance_changes(self):
        self.assertEqual(self.view(), {"state":"off","authorization_version":0,"items":[]})
        self.enable()
        self.start()
        lease = self.session()["lease"]
        ref, audio = self.event()
        snapshot_before = self.call(self.base+"/snapshot")
        raw = self.call(self.base + "/transcript")
        self.window(lease, vector=[0.1], status=400)
        accepted = self.window(lease)
        self.assertEqual(accepted, {"state":"accepted","missing_windows":0})
        owner = self.view(ref)
        self.assertEqual(owner["items"], [{**ref,"state":"anonymous","group":"g1"}])
        self.assertEqual(self.call(self.base + "/transcript"), raw)
        after = self.call(self.base+"/snapshot")
        self.assertEqual(after["segments"], snapshot_before["segments"])
        self.assertNotIn("anonymous_group", audio["payload"])
        self.assertNotIn("speaker_attribution", after["meeting"])

    def test_nonowner_and_foreign_owner_cannot_infer_meeting_or_any_grant(self):
        other_project = self.wb.store.seed(synthetic=True)
        foreign_actor = {"Authorization": "Bearer " + other_project["members"][0]["token"]}
        unauthorized = self.view(headers=self.member, status=404)
        self.assertEqual(self.view(headers=foreign_actor, status=404), unauthorized)
        self.enable()
        self.start()
        self.session()
        self.assertEqual(self.view(headers=self.member, status=404), unauthorized)
        self.assertEqual(self.view(headers=foreign_actor, status=404), unauthorized)
        self.assertEqual(self.call(self.route + "permissions", {"expected_version":1,"enabled":False},
                                   headers=self.member, status=404), unauthorized)

    def test_scope_boundary_replay_and_revoke_prevent_late_refresh(self):
        self.enable()
        self.start()
        self.session(headers=self.speech, status=404)
        self.session(self.scope("system"), status=409)
        lease = self.session()["lease"]
        self.window(lease, status=409)  # no durable source frontier yet
        ref, _ = self.event()
        self.window(lease)
        self.assertEqual(self.window(lease), {"state":"duplicate"})
        self.window(lease, ranges=[], status=409)
        self.window(lease, self.scope("system"), n=2, status=409)
        self.enable(expected=1, enabled=False)
        self.assertEqual(self.view(ref)["items"], [])
        self.window(lease, n=2, status=409)
        self.enable(expected=2, status=409)  # no rolling back into pre-consent frames
        self.assertEqual(self.view(ref)["authorization_version"], 2)

    def test_epoch_and_track_are_distinct_and_multispeaker_never_inherits_first(self):
        self.enable()
        self.start(sources=("microphone","system"))
        mic, system = self.session()["lease"], self.session(self.scope("system"))["lease"]
        ref_mic, _ = self.event()
        ref_system, _ = self.event("system")
        self.window(mic, ranges=[
            {"quality":"speech","anonymous_group":"g1","start_ms":0,"end_ms":900},
            {"quality":"speech","anonymous_group":"g2","start_ms":900,"end_ms":1000},
        ])
        self.window(system, self.scope("system"))
        self.call(self.base+"/utterances", {"text":"纯文字补充"})
        self.assertEqual(self.view(ref_mic, ref_system)["items"], [
            {**ref_mic,"state":"multiple"}, {**ref_system,"state":"anonymous","group":"g1"}])
        snapshot = self.call(self.base+"/snapshot")
        only_manual = next(s for s in snapshot["segments"] if s["capture_epoch"]=="manual")
        self.assertEqual(self.view({"segment_id":only_manual["segment_id"],"revision":only_manual["revision"]})["items"][0]["state"],
                         "unavailable")
        self.window(system, self.scope("system",epoch="other"), status=409)

    def test_restart_and_transcript_revision_never_reenable_stale_action(self):
        self.enable()
        self.start()
        lease = self.session()["lease"]
        ref, _ = self.event()
        self.window(lease)
        self.event(seq=2, rev=2)
        self.assertEqual(self.view(ref)["items"][0]["state"], "stale")
        self.wb.boot_id = "synthetic-another-boot"
        self.window(lease, status=409)

    def test_lost_window_is_not_filled_by_dominant_neighbouring_group(self):
        self.enable()
        self.start()
        lease = self.session()["lease"]
        ref, _ = self.event(end=2000)
        self.window(lease, end=900)
        result = self.window(lease, n=3, start=950, end=2000)
        self.assertEqual(result["missing_windows"], 1)
        self.assertEqual(self.view(ref)["items"][0]["state"], "unresolved")
        self.assertEqual(self.window(lease, n=3, start=950, end=2000), {"state":"duplicate"})

    def test_partial_meeting_deletion_already_erases_attribution_scope_and_data(self):
        from live.speaker_attribution import SPEAKER_GRANT, SPEAKER_SESSION, SPEAKER_WINDOW

        self.enable()
        self.start()
        lease = self.session()["lease"]
        ref, _ = self.event()
        self.window(lease)
        m = self.call(self.base+"/snapshot")["meeting"]
        capture = self.wb.writer_for(m).path(m["recordings"][0]["path"])
        capture.write_bytes(b"isolated synthetic fixture recording")
        self.call("/internal" + self.base + "/audio-events", {
            "meeting_id":self.mid,"capture_epoch":"track","stream_id":"microphone-track","source":"microphone",
            "seq":8,"type":"audio.recording","occurred_at":"2026-12-21T09:00:00Z",
            "state":"saved","frames_received":16000,"audio_end_ms":1000},
            headers=self.agent)
        self.call(self.base+"/capture/finish", {"capture_epoch":"track","saved":True}, headers=self.speech)
        with patch("live.workbench.shutil.rmtree", side_effect=PermissionError("synthetic delayed cleanup")):
            response = self.client.delete(self.base, json={"confirmation":self.mid}, headers=self.owner)
        self.assertEqual(response.status_code, 409, response.get_json())
        self.assertEqual(response.get_json()["deletion_state"], "delete_failed")
        self.view(ref, status=404)
        self.window(lease, status=404)
        with self.wb.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind IN (?,?,?)",
                                        (SPEAKER_GRANT, SPEAKER_SESSION, SPEAKER_WINDOW)).fetchone())

    def test_inapplicable_routes_cannot_be_enabled_outside_experimental_test_config(self):
        self.assertEqual(self.view()["state"], "off")
        app = create_app(self.wb.store.path.with_name("default-off.sqlite3"),
                         {"TESTING": True, "WORKBENCH_ROOT":self.wb.store.path.parent/"other"})
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        token = wb.store.seed(fixture=True)["members"][0]["token"]
        response = app.test_client().post(self.route+"permissions", json={"expected_version":0,"enabled":True},
                                          headers={"Authorization":"Bearer "+token})
        self.assertEqual(response.status_code, 404)
