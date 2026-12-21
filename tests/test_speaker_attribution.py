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
        fixture = Path(temporary.name).resolve()
        folder = fixture / "app"
        self.app = create_app(folder / "state" / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
            "WORKBENCH_SPEAKER_AUTHORITY_ROOT": fixture / "authority",
            "WORKBENCH_SPEAKER_BACKUP_ROOT": folder,
            "WORKBENCH_SPEAKER_READING_ROOT": fixture / "managed-reading",
            "WORKBENCH_SPEAKER_TEST_TOKEN": "synthetic-speaker-host-token",
            "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": "synthetic-vault-host-token",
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

    def event(self, source="microphone", *, epoch="track", start=0, end=1000, seq=1, rev=1, state="final", sid="s", text="原话不是 120 万元，是 12 万元。"):
        payload = {**self.scope(source, epoch), "meeting_id":self.mid,"seq":seq,"audio_start_ms":start,"audio_end_ms":end,
                   "type":"transcript."+state,"occurred_at":"2026-12-21T09:00:00Z", "segment_id":sid, "revision":rev,
                   "text":text}
        payload.pop("authorization_version")
        if state == "retracted":
            payload.pop("text")
        event = self.call("/internal"+self.base+"/audio-events", payload, headers=self.agent)
        return {"segment_id":f"{epoch}:{source}-{epoch}:{sid}","revision":rev}, event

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
        self.assertEqual(owner["items"], [{**ref,"state":"anonymous","group":"g1",
                                          "epoch":"track","source":"microphone","attribution_version":0}])
        self.assertEqual(self.call(self.base + "/transcript"), raw)
        after = self.call(self.base+"/snapshot")
        self.assertEqual(after["segments"], snapshot_before["segments"])
        self.assertNotIn("anonymous_group", audio["payload"])
        self.assertNotIn("speaker_attribution", after["meeting"])

    def test_distant_review_refs_do_not_consume_each_others_window_budget(self):
        self.enable()
        self.start()
        lease = self.session()["lease"]
        refs = [self.event(sid=f"sparse{i}", seq=i+1, start=i*1000, end=(i+1)*1000)[0] for i in range(7)]
        for i in range(7):
            self.window(lease, n=i+1, start=i*1000, end=(i+1)*1000)
        with patch("live.speaker_attribution.MAX_WINDOWS_PER_PAGE", 2):
            self.apply(self.preview([refs[-1], refs[0]], label="两端单独核对"), "distant-segments-01")
            viewed = self.view(refs[-1], refs[0])["items"]
            self.assertEqual([r["segment_id"] for r in viewed], [refs[-1]["segment_id"], refs[0]["segment_id"]])
            self.assertEqual([r["state"] for r in viewed], ["confirmed", "confirmed"])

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
            {**ref_mic,"state":"multiple","source":"microphone","epoch":"track","attribution_version":0},
            {**ref_system,"state":"anonymous","group":"g1","source":"system","epoch":"track","attribution_version":0}])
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

    def preview(self, refs, *, label=None, action="label", status=200):
        return self.call(self.route+"preview", {"refs":refs,"display_name":label, "action":action},
                         status=status)

    def apply(self, preview, operation, *, status=200):
        return self.call(self.route+"apply", {"preview_id":preview["preview_id"], "operation_id":operation}, status=status)

    def undo(self, previous, operation, *, status=200):
        return self.call(self.route+"undo", {"previous_operation_id":previous,"operation_id":operation},
                         status=status)

    def _two_stable_speakers(self):
        self.enable()
        self.start()
        lease = self.session()["lease"]
        first, _ = self.event(sid="s1")
        second, _ = self.event(sid="s2", seq=2, start=1000, end=2000)
        self.window(lease, end=2000, ranges=[
            {"quality":"speech","anonymous_group":"g1","start_ms":0,"end_ms":1000},
            {"quality":"speech","anonymous_group":"g2","start_ms":1000,"end_ms":2000},
        ])
        return first, second

    def test_manual_preview_scope_idempotency_and_atomic_late_write(self):
        first,second = self._two_stable_speakers()
        initial = self.call(self.base+"/transcript")
        stale = self.preview([first,second], label="临时称呼")
        single = self.preview([second], label="合成发言人乙")
        receipt = self.apply(single, "another-window-00001")
        self.assertEqual(receipt, self.apply(single, "another-window-00001"))
        self.apply(stale, "first-window-000000", status=409)
        items = self.view(first, second)["items"]
        self.assertEqual(items[0]["state"], "anonymous")
        self.assertEqual(items[1]["display_name"], "合成发言人乙")
        self.assertEqual(self.call(self.base+"/transcript"), initial)
        self.assertNotIn("合成发言人乙", str(self.call(self.base+"/snapshot")))
        self.undo("another-window-00001", "undo-other-00000001")
        self.assertEqual(self.view(second)["items"][0]["attribution_version"], 2)
        self.assertEqual(self.view(second)["items"][0]["state"], "anonymous")
        self.undo("another-window-00001", "undo-other-00000002", status=409)

    def test_scope_change_and_competing_revision_never_restore_old_label(self):
        first,second = self._two_stable_speakers()
        self.apply(self.preview([first], label="本地板书"), "display-name-000001")
        self.apply(self.preview([first], label="另一个称呼"), "display-name-000002")
        self.undo("display-name-000001", "competing-undo-00001", status=409)
        stale = self.preview([second], label="晚到称呼")
        self.event(sid="s2", seq=3, rev=2, start=1000, end=2000)
        self.apply(stale, "late-apply-00000001", status=409)
        self.enable(expected=1, enabled=False)
        self.undo("display-name-000002", "after-revoke-000001", status=404)
        self.assertEqual(self.view(first)["items"], [])

    def test_synthetic_snapshot_signal_only_for_eligible_loopback_owner(self):
        owner_response = self.client.get(self.base + "/snapshot", headers=self.owner)
        self.assertTrue(owner_response.json["capabilities"]["speaker_attribution_review"])
        self.assertEqual(owner_response.json["capabilities"]["speaker_attribution_version"], 0)
        self.assertEqual(owner_response.headers["Cache-Control"], "no-store")
        self.assertNotIn("ETag", owner_response.headers)
        self.assertNotIn("speaker_attribution_review", self.call(self.base+"/snapshot", headers=self.member)["capabilities"])
        remote = self.client.get(self.base+"/snapshot", headers=self.owner, environ_overrides={"REMOTE_ADDR":"192.0.2.123"})
        self.assertNotIn("speaker_attribution_review", remote.json["capabilities"])

    def test_anonymous_merge_split_are_explicit_and_do_not_merge_people(self):
        first,second = self._two_stable_speakers()
        self.apply(self.preview([first,second], action="merge"), "merge-local-0000001")
        a,b = self.view(first,second)["items"]
        self.assertEqual(a["manual_group"], b["manual_group"])
        self.assertEqual(a["state"], "anonymous")
        self.assertNotIn("display_name", a)
        self.apply(self.preview([second], action="split"), "split-local-0000001")
        self.assertNotEqual(*(i["manual_group"] for i in self.view(first,second)["items"]))
        self.apply(self.preview([first], label="合成甲"), "label-local-0000001")
        self.apply(self.preview([second], label="合成乙"), "label-local-0000002")
        self.preview([first,second], action="merge", status=409)

    def _archived_named_fixture(self, *, label=True, write_track=None, track_frames=64000):
        self.enable()
        self.start()
        lease = self.session()["lease"]
        refs = [self.event(sid="s"+str(i), seq=i+1, start=i*1000, end=(i+1)*1000, text=sentence)[0]
                for i,sentence in enumerate(["能周五交吗？", "原话不是 120 万元，是 12 万元。", "我来交。",
                                             "这是多人区间。"])]
        self.window(lease, end=4000, ranges=[
            {"quality":"speech","anonymous_group":"g1","start_ms":0,"end_ms":2000},
            {"quality":"speech","anonymous_group":"g2","start_ms":2000,"end_ms":3000},
            {"quality":"overlap","start_ms":3000,"end_ms":4000},
        ])
        if label:
            self.apply(self.preview(refs[:2], label="合成人 <同名>"), "named-confirm-000001")
            self.apply(self.preview(refs[2:3], label="合成人 <同名>"), "named-confirm-000002")
        self.call(self.base+"/utterances", {"text":"仅是手工补充。"})
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db,"wb_meeting",self.mid)
            path = Path(meeting["output_root"]) / meeting["recordings"][0]["path"]
        if write_track:
            write_track(path)
        else:
            path.write_bytes(b"synthetic media placeholder used only to seal an archive")
        for seq, kind, extra in [(8,"audio.recording",{"state":"saved","frames_received":track_frames,"audio_end_ms":4000}),
                                 (9,"audio.status",{"state":"stopped"})]:
            self.call("/internal"+self.base+"/audio-events",
                      {"meeting_id":self.mid,"capture_epoch":"track","source":"microphone","stream_id":"microphone-track",
                       "seq":seq,"type":kind,"occurred_at":"2026-12-21T09:00:00Z",**extra}, headers=self.agent)
        self.call(self.base+"/capture/finish", {"capture_epoch":"track","saved":True},headers=self.speech)
        self.call(self.base+"/controls", {"action":"end"})
        with self.wb.store.read_transaction() as db:
            ended = self.wb.store._get(db,"wb_meeting",self.mid)["ended_at"]
        with patch("live.transcript_reading_archive.time.time",return_value=ended+16):
            self.assertTrue(self.wb.publish_due_transcript_readings())
        named_route = self.route + "named-reading"
        anonymous_filename = self.call(self.base+"/transcript-reading")["filename"]
        return refs, named_route, path.parent / anonymous_filename

    def test_named_reading_opt_in_is_independent_and_respects_confirmed_boundaries(self):
        refs, route, anonymous = self._archived_named_fixture()
        before = anonymous.read_bytes()
        original = self.call(self.base+"/files/transcript")
        self.assertEqual(self.call(route)["state"],"not_generated")
        self.call(route, headers=self.member, status=404)
        self.call(route, {"expected_authorization_version":2}, status=409)
        result = self.call(route, {"expected_authorization_version":1})
        self.assertEqual(result["state"],"ready")
        self.assertEqual(result, self.call(route, {"expected_authorization_version":1}))
        self.assertRegex(result["filename"], r"^[a-f0-9]{32}\.html$")
        folder = self.wb.speaker_named_reading.path
        output = folder / result["filename"]
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        document = output.read_text()
        self.assertEqual(document.count("合成人 &lt;同名&gt;"), 3)  # a shared name/group alone is not a confirmed identity
        self.assertNotIn("合成人 <同名>",document)
        expected = ["能周五交吗？","原话不是 120 万元，是 12 万元。","我来交。","这是多人区间。","仅是手工补充。"]
        self.assertEqual(sorted(expected, key=document.index),expected)
        self.assertEqual(document.count('id="original-'),len(expected))
        self.assertIn("文字补充",document)
        self.assertIn("另存或已复制的副本无法",document)
        self.assertNotIn("合成人",str(self.call(self.base+"/snapshot")))
        self.assertNotIn("合成人",before.decode())
        self.assertEqual(anonymous.read_bytes(),before)
        self.assertEqual(self.call(self.base+"/files/transcript"),original)

    def test_managed_named_html_is_not_part_of_the_ordinary_application_backup(self):
        import shutil
        from live.speaker_named_reading import SpeakerNamedReading
        _, route, anonymous = self._archived_named_fixture()
        original = anonymous.read_bytes()
        config = self.app.config
        before = self.wb.speaker_named_reading
        backup, authority = config["WORKBENCH_SPEAKER_BACKUP_ROOT"], config["WORKBENCH_SPEAKER_AUTHORITY_ROOT"]
        for untrusted in (None, backup / "named-reading", authority, authority / "named-reading"):
            wrong = SpeakerNamedReading(before.speaker, managed_root=untrusted,
                                        backup_root=backup, authority_root=authority)
            self.assertIsNone(wrong.path)
            self.assertEqual(wrong.status(self.wb.store.authenticate(self.owner["Authorization"][7:]), self.mid)["state"],
                             "storage_unavailable")
        result = self.call(route, {"expected_authorization_version": 1})
        managed = before.path / result["filename"]
        self.assertFalse(managed.is_relative_to(backup))
        self.assertFalse(managed.is_relative_to(authority))
        self.assertIn("合成人 &lt;同名&gt;", managed.read_text())
        self.call(route + "/read", {"expected_authorization_version": 1, "filename": result["filename"]})
        copied = shutil.copytree(backup, backup.with_name("ordinary-app-copy"))
        self.assertFalse(list(copied.rglob(result["filename"])))
        self.assertTrue((copied / anonymous.relative_to(backup)).is_file())
        unrelated = backup.with_name("independent-owner-saved.html")
        unrelated.write_bytes(managed.read_bytes())
        self.enable(expected=1, enabled=False)
        self.assertFalse(managed.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(anonymous.read_bytes(), original)

    def test_named_edit_and_revocation_retire_exact_current_without_touching_user_copy(self):
        refs, route, anonymous = self._archived_named_fixture()
        before = anonymous.read_bytes()
        named_folder = self.wb.speaker_named_reading.path
        one = named_folder / self.call(route,{"expected_authorization_version":1})["filename"]
        independent = named_folder.parent / "owner-kept-copy.html"
        independent.write_bytes(one.read_bytes())
        self.apply(self.preview(refs[:1], label="修订后的合成称呼"), "rename-track-0000001")
        self.assertFalse(one.exists())
        self.assertFalse(self.call(route)["ready"])
        two = named_folder / self.call(route,{"expected_authorization_version":1})["filename"]
        self.assertNotEqual(one,two)
        self.assertIn("修订后的合成称呼",two.read_text())
        self.assertIn("第 2 版",two.read_text())
        self.enable(expected=1,enabled=False)
        self.assertFalse(two.exists())
        self.assertFalse(self.call(route)["ready"])
        self.call(route,{"expected_authorization_version":1},status=404)
        self.assertEqual(anonymous.read_bytes(),before)
        self.assertIn("合成人 &lt;同名&gt;",independent.read_text())

    def test_user_edited_named_file_is_reported_and_not_removed_during_recovery(self):
        refs, route, anonymous = self._archived_named_fixture()
        folder = self.wb.speaker_named_reading.path
        result = self.call(route, {"expected_authorization_version":1})
        path = folder / result["filename"]
        path.write_text("所有者另加的批注")
        self.assertEqual(self.call(route)["state"], "file_waiting_update")
        self.assertNotIn("filename",self.call(route))
        self.enable(expected=1, enabled=False)
        self.wb.recover()
        self.assertEqual(self.call(route)["state"], "cleanup_pending")
        self.assertEqual(path.read_text(),"所有者另加的批注")
        self.assertTrue(anonymous.is_file())

    def test_named_default_without_confirmed_identity_refuses_file_creation(self):
        _, route, anonymous = self._archived_named_fixture(label=False)
        self.call(route, {"expected_authorization_version":1},status=409)
        self.assertFalse(self.wb.speaker_named_reading.path.exists())
        self.assertTrue(anonymous.is_file())


    def test_named_generation_rechecks_authority_after_successful_local_write(self):
        _, route, anonymous = self._archived_named_fixture()
        named = self.wb.speaker_named_reading
        owner = self.wb.store.authenticate(self.owner["Authorization"].removeprefix("Bearer "))
        disk_verify = named._verify
        interrupted = []

        def revoke_once(folder, record, **kwargs):
            info = disk_verify(folder, record, **kwargs)
            if not interrupted:
                interrupted.append(True)
                from live.speaker_attribution import AttributionPermission
                named.speaker.configure(owner, self.mid, AttributionPermission(expected_version=1, enabled=False))
            return info

        with patch.object(named, "_verify", side_effect=revoke_once):
            self.call(route, {"expected_authorization_version":1},status=404)
        self.assertEqual(interrupted,[True])
        self.assertEqual(self.call(route)["state"], "not_generated")
        self.assertFalse(list(named.path.glob("*.html")))
        self.assertTrue(anonymous.is_file())

    def test_named_partial_staging_recovers_without_publishing_semi_written_data(self):
        import os
        _, route, anonymous = self._archived_named_fixture()
        before = anonymous.read_bytes()
        named = self.wb.speaker_named_reading
        owner = self.wb.store.authenticate(self.owner["Authorization"].removeprefix("Bearer "))
        from live.speaker_named_reading import NamedReadingRequest

        class InterruptedDuringWrite(BaseException):
            pass

        def partial_write(fd, content):
            os.write(fd, content[: max(1, len(content) // 2)])
            os.fsync(fd)
            raise InterruptedDuringWrite

        with patch.object(named, "_write_staging", side_effect=partial_write):
            with self.assertRaises(InterruptedDuringWrite):
                named.generate(owner, self.mid, NamedReadingRequest(expected_authorization_version=1))
        scratch = list(named.path.glob(".*.part"))
        self.assertEqual(len(scratch), 1)
        self.assertGreater(scratch[0].stat().st_size,0)
        self.assertFalse(list(named.path.glob("*.html")))
        self.wb.recover()
        self.assertFalse(scratch[0].exists())
        self.assertEqual(self.call(route)["state"],"not_generated")
        self.assertEqual(anonymous.read_bytes(), before)

    def test_named_reservation_failure_does_not_leave_an_unregistered_slot(self):
        from live.speaker_named_reading import NAMED_READING
        _, route, anonymous = self._archived_named_fixture()
        named = self.wb.speaker_named_reading
        original_put = self.wb.store._put

        def fail_reserve(db, kind, key, entry):
            if kind == NAMED_READING and entry["state"] == "pending":
                raise OSError("controlled failure saving reservation")
            return original_put(db, kind, key, entry)

        with patch.object(self.wb.store, "_put", side_effect=fail_reserve):
            self.call(route, {"expected_authorization_version":1}, status=409)
        self.assertEqual(list(named.path.iterdir()),[])
        self.assertTrue(anonymous.is_file())

    def test_unlink_without_directory_sync_retains_retriable_cleanup_record(self):
        import os
        import stat
        _, route, anonymous = self._archived_named_fixture()
        before = anonymous.read_bytes()
        named = self.wb.speaker_named_reading
        path = named.path / self.call(route, {"expected_authorization_version":1})["filename"]
        keep = named.path.parent / "outside-library-saved-copy.html"
        keep.write_bytes(path.read_bytes())
        fsync = os.fsync
        reading_folder = named.path.stat()

        def sync_controlled(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and os.path.samestat(os.fstat(fd), reading_folder):
                raise OSError("directory sync denied for this recovery attempt")
            fsync(fd)

        with patch("live.speaker_named_reading.os.fsync", side_effect=sync_controlled):
            self.enable(expected=1, enabled=False)
            self.assertFalse(path.exists())
            self.assertEqual(self.call(route)["state"],"cleanup_pending")
        self.wb.recover()
        self.assertEqual(self.call(route)["state"],"not_generated")
        self.assertIn("合成人 &lt;同名&gt;",keep.read_text())
        self.assertEqual(anonymous.read_bytes(), before)

    def test_interrupted_publish_recognizes_two_registered_temporary_links(self):
        _, route, anonymous = self._archived_named_fixture()
        named = self.wb.speaker_named_reading
        owner = self.wb.store.authenticate(self.owner["Authorization"].removeprefix("Bearer "))
        from live.speaker_named_reading import NamedReadingRequest

        class InterruptedAfterLink(BaseException):
            pass

        with patch.object(named, "_known_unlink", side_effect=InterruptedAfterLink):
            with self.assertRaises(InterruptedAfterLink):
                named.generate(owner, self.mid, NamedReadingRequest(expected_authorization_version=1))
        self.assertEqual(len(list(named.path.glob(".*.part"))),1)
        self.assertEqual(len(list(named.path.glob("*.html"))),1)
        self.wb.recover()
        self.assertEqual(list(named.path.iterdir()),[])
        self.assertFalse(self.call(route)["ready"])
        self.assertTrue(anonymous.is_file())

    def test_incomplete_tail_cannot_be_turned_into_an_early_name(self):
        self.enable()
        self.start()
        lease=self.session()["lease"]
        ref,_=self.event(end=10_000)
        self.window(lease,end=8_600)
        awaiting=self.view(ref)["items"][0]
        self.assertEqual(awaiting["state"],"unresolved")
        self.assertEqual(awaiting["basis_state"],"awaiting_coverage")
        self.assertNotIn("group",awaiting)
        self.preview([ref],label="不能提前确认",status=409)
        self.window(lease,n=2,start=8_600,end=10_000)
        self.assertEqual(self.view(ref)["items"][0]["state"],"anonymous")
        self.apply(self.preview([ref],label="完整覆盖后的称呼"),"full-coverage-00001")
        self.assertEqual(self.view(ref)["items"][0]["state"],"confirmed")

    def test_short_second_speaker_still_blocks_whole_utterance_confirmation(self):
        self.enable()
        self.start()
        lease=self.session()["lease"]
        ref,_=self.event(end=10_000)
        self.window(lease,end=8_600)
        self.preview([ref],label="不能提前确认",status=409)
        self.window(lease,n=2,start=8_600,end=10_000,ranges=[
            {"quality":"speech","start_ms":8_600,"end_ms":10_000,"anonymous_group":"g2"}])
        self.assertEqual(self.view(ref)["items"][0]["state"],"multiple")
        self.preview([ref],label="不能替两个人署名",status=409)

    def test_only_explicit_verified_silence_closes_the_gap(self):
        self.enable()
        self.start()
        lease=self.session()["lease"]
        ref,_=self.event(end=10_000)
        self.window(lease,end=10_000,ranges=[
            {"quality":"speech","start_ms":0,"end_ms":7_500,"anonymous_group":"g1"},
            {"quality":"silence","start_ms":7_500,"end_ms":10_000},
        ])
        self.assertEqual(self.view(ref)["items"][0]["state"],"anonymous")
        unknown,_=self.event(seq=2,start=10_000,end=20_000,sid="has-hole")
        self.window(lease,n=2,start=10_000,end=20_000,ranges=[
            {"quality":"speech","start_ms":10_000,"end_ms":18_600,"anonymous_group":"g1"}])
        # The window envelope reaches the end but its time analysis doesn't.
        self.assertEqual(self.view(unknown)["items"][0]["basis_state"],"awaiting_coverage")
        self.preview([unknown],label="覆盖不够",status=409)

    def test_late_trusted_audio_gap_invalidates_label_as_evidence_without_erasing_original(self):
        self.enable()
        self.start()
        lease=self.session()["lease"]
        ref,_=self.event(end=10_000)
        self.window(lease,end=10_000)
        self.apply(self.preview([ref],label="已锁称呼"),"confirmed-before-gap1")
        self.assertEqual(self.view(ref)["items"][0]["state"],"confirmed")
        before=self.call(self.base+"/transcript")
        gap={**self.scope(),"seq":2,"meeting_id":self.mid,
             "type":"audio.gap","occurred_at":"2026-12-21T09:00:01Z","audio_start_ms":8_600,"audio_end_ms":10_000,
             "code":"capture_interrupted"}
        gap.pop("authorization_version")
        self.call("/internal"+self.base+"/audio-events",gap,headers=self.agent)
        revised=self.view(ref)["items"][0]
        self.assertEqual(revised["state"],"unresolved")
        self.assertTrue(revised["review_required"])
        self.assertNotIn("display_name",revised)
        self.preview([ref],label="不能作为新证据",status=409)
        self.assertEqual(self.call(self.base+"/transcript"),before)

    def test_managed_reading_preview_is_plain_text_from_the_actual_current_artifact(self):
        import hashlib
        _, route, anonymous = self._archived_named_fixture()
        before=anonymous.read_bytes()
        result=self.call(route,{"expected_authorization_version":1})
        request={"expected_authorization_version":1,"filename":result["filename"]}
        self.call(route+"/read",request,headers=self.member,status=404)
        self.call(route+"/read",{**request,"filename":"ordinary-user-copy.html"},status=400)
        self.call(route+"/read",{**request,"expected_authorization_version":2},status=409)
        response=self.client.post(route+"/read",json=request,headers=self.owner)
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(response.content_type,"application/json")
        self.assertEqual(response.headers["Cache-Control"],"no-store")
        viewed=response.json
        actual=(self.wb.speaker_named_reading.path/result["filename"]).read_bytes()
        self.assertEqual(viewed["sha256"],hashlib.sha256(actual).hexdigest())
        self.assertEqual([v["ordinal"] for block in viewed["blocks"] for v in block["paragraphs"]],
                         [1,2,3,4,5])
        self.assertEqual([v["text"] for block in viewed["blocks"] for v in block["paragraphs"]],[
            "能周五交吗？","原话不是 120 万元，是 12 万元。","我来交。","这是多人区间。","仅是手工补充。"])
        self.assertEqual([block.get("name") for block in viewed["blocks"]],["合成人 <同名>","合成人 <同名>","合成人 <同名>",None,None])
        self.assertEqual(viewed["blocks"][-1]["kind"],"note")
        self.assertNotIn("script",viewed)
        self.assertNotIn("path",viewed)
        self.assertNotIn("html",viewed)  # the only filename is the opaque chosen artifact
        self.assertEqual(anonymous.read_bytes(),before)

    def test_managed_reading_preview_refuses_a_user_edited_file_without_modifying_it(self):
        _, route, _ = self._archived_named_fixture()
        result=self.call(route,{"expected_authorization_version":1})
        path=self.wb.speaker_named_reading.path/result["filename"]
        path.write_text("用户编辑后的另存版本")
        self.call(route+"/read",{"expected_authorization_version":1,"filename":result["filename"]},status=409)
        self.assertEqual(path.read_text(),"用户编辑后的另存版本")

    def test_managed_preview_rechecks_a_revocation_after_reading_the_file(self):
        _, route, _ = self._archived_named_fixture()
        actual=self.call(route,{"expected_authorization_version":1})
        named=self.wb.speaker_named_reading
        owner=self.wb.store.authenticate(self.owner["Authorization"].removeprefix("Bearer "))
        verify=named._verify
        occurred=[]

        def read_then_revoke(fd,entry,**kwargs):
            content=verify(fd,entry,**kwargs)
            if kwargs.get("read_bytes") and not occurred:
                occurred.append(True)
                from live.speaker_attribution import AttributionPermission
                named.speaker.configure(owner,self.mid,AttributionPermission(enabled=False,expected_version=1))
            return content

        with patch.object(named,"_verify",side_effect=read_then_revoke):
            result=self.call(route+"/read",{"expected_authorization_version":1,"filename":actual["filename"]},status=404)
        self.assertEqual(occurred,[True])
        self.assertNotIn("blocks",result)
        self.assertFalse(self.call(route)["ready"])

    def test_managed_preview_cannot_open_a_prior_version_after_label_change(self):
        refs, route, _ = self._archived_named_fixture()
        first=self.call(route,{"expected_authorization_version":1})
        self.apply(self.preview(refs[:1],label="新显示称呼"),"change-previews-0001")
        latest=self.call(route,{"expected_authorization_version":1})
        self.assertNotEqual(first["filename"],latest["filename"])
        self.call(route+"/read",{"expected_authorization_version":1,"filename":first["filename"]},status=409)
        served=self.call(route+"/read",{"expected_authorization_version":1,"filename":latest["filename"]})
        self.assertEqual(served["blocks"][0]["name"],"新显示称呼")

    def test_real_evidence_route_is_separate_and_actual_meeting_delete_removes_permission_links(self):
        refs, _, anonymous=self._archived_named_fixture()
        before=anonymous.read_bytes()
        evidence=self.base+"/speaker-evidence/"
        snapshot=self.call(self.base+"/snapshot")
        self.assertTrue(snapshot["capabilities"]["speaker_confirmed_evidence_review"])
        original=self.call(self.base+"/files/transcript")
        link=self.call(evidence+"link",{"reference":refs[0],"expected_attribution_version":1,
            "expected_authorization_version":1,"expected_link_version":0,"create_person":True,
            "classification":"reported_speech","confirmed":True})
        query={"person_id":link["person_id"]}
        self.call(evidence+"lookup",query,headers=self.member,status=404)
        answer=self.call(evidence+"lookup",query)
        self.assertEqual(answer["state"],"confirmed_quotes")
        self.assertEqual(answer["quotes"][0]["quote"],"能周五交吗？")
        self.assertEqual(answer["quotes"][0]["classification"],"reported_speech")
        self.assertNotIn("owner",answer["quotes"][0])
        opts={**refs[0],"expected_authorization_version":1,"expected_attribution_version":1,
              "expected_link_version":link["link_version"]}
        appendix=self.call(evidence+"minutes",{"include_confirmed_quotes":True,"refs":[opts]})
        self.assertEqual(appendix["state"],"local_named_quote_appendix")
        self.assertEqual(appendix["quotes"],answer["quotes"])
        self.assertEqual(self.view(refs[0])["items"][0]["evidence_link_version"],1)
        self.call(evidence+"unlink",{"segment_id":refs[0]["segment_id"],"expected_link_version":1,"confirmed":True})
        relinkable=self.view(refs[0])["items"][0]
        self.assertEqual(relinkable["evidence_link_version"],2)
        self.assertNotIn("person_id",relinkable)
        self.assertEqual(anonymous.read_bytes(),before)
        self.assertEqual(self.call(self.base+"/files/transcript"),original)
        deleted=self.client.delete(self.base,json={"confirmation":self.mid},headers=self.owner)
        self.assertEqual(deleted.status_code,200,deleted.json)
        self.call(evidence+"lookup",query,status=404)
        with self.wb.store.read_transaction() as db:
            from live.speaker_confirmed_evidence import LINK,HISTORY
            amount=db.execute("SELECT COUNT(*) FROM records WHERE kind IN (?,?) AND id>=? AND id<?",
                              (LINK,HISTORY,self.mid+":",self.mid+";")).fetchone()[0]
        self.assertEqual(amount,0)
