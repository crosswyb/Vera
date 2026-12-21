"""Only synthetic metadata and fictional receipts; no actual vault is used."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import wave
from unittest.mock import patch

from live.speaker_profiles import SAMPLE, _get
from live_api import create_app
from tests import test_speaker_attribution as harness


class SpeakerProfilesTest(unittest.TestCase):
    def setUp(self):
        self.qa = harness.AttributionTest("test_named_reading_opt_in_is_independent_and_respects_confirmed_boundaries")
        self.qa.setUp()
        self.addCleanup(self.qa.doCleanups)
        self.wb = self.qa.wb
        self.controller = self.wb.speaker_profiles
        self.vault_headers = {**self.qa.agent, "X-Vera-Speaker-Vault-Token":"synthetic-vault-host-token"}
        self.owner = self.wb.store.authenticate(self.qa.owner["Authorization"].removeprefix("Bearer "))
        self.agent = self.wb.store.authenticate(self.qa.agent["Authorization"].removeprefix("Bearer "))
        self.api="/live/v2/speaker-profiles"

    def fresh(self):
        self.qa.mid = self.qa.call("/live/v2/meetings",
                                   {"title":"第二个合成场次", "data_scope":"synthetic", "permissions":{}},status=201)["id"]
        self.qa.base = "/live/v2/meetings/"+self.qa.mid
        self.qa.route=self.qa.base+"/speaker-attribution/"
        self.qa.internal="/internal"+self.qa.route
        self.qa.enable()
        return self.qa.mid

    def entry(self, ref, *, mid=None, **extra):
        return {"meeting_id":self.qa.mid if mid is None else mid,"reference":ref,
                "expected_attribution_version":1,"expected_authorization_version":1,
                "consent":{"proof_ref":"local-SyntheticConsent2026","purposes":["enroll"],
                           "expires_at":int(self.controller.now())+900},**extra}

    def enroll(self, *entries, headers=None, status=200):
        return self.qa.call(self.api+"/enroll",{"entries":entries},headers=headers,status=status)

    def host(self,sid,action,payload,*,headers=None,status=200):
        return self.qa.call("/internal"+self.api+"/samples/"+sid+"/"+action,payload,
                            headers=self.vault_headers if headers is None else headers,status=status)

    def advance(self, row, action="store"):
        return self.host(row["sample_id"],"claim",{"sample_version":row["sample_version"],"purpose":action})

    def receipt(self,row,lease,outcome,status=200):
        return self.host(row["sample_id"],"receipt",{"sample_version":row["sample_version"],
                         "lease":lease["lease"],"outcome":outcome},status=status)

    def finish(self,row):
        lease=self.advance(row)
        self.receipt(row,lease,"prepared")
        self.assertEqual(self.receipt(row,lease,"activated")["state"],"active")

    def lookup(self,row):
        with self.wb.store.read_transaction() as db:
            return _get(db,SAMPLE,row["sample_id"])

    def test_unselected_pending_batch_does_not_confuse_name_with_consent(self):
        refs, _, _ = self.qa._archived_named_fixture()
        request = [self.entry(refs[0]), self.entry(refs[1], selected=True, consent=None),
                   self.entry(refs[2], selected=True)]
        response = self.enroll(*request)
        self.assertEqual([item["state"] for item in response["results"]],
                         ["not_selected","needs_review","waiting_vault"])
        eligible = response["results"][-1]
        inventory = self.qa.call(self.api)
        self.assertEqual(inventory["voice_matching"],"not_validated")
        self.assertEqual(inventory["profiles"][0]["samples"]["waiting_vault"],1)
        self.assertEqual(inventory["profiles"][0]["display_name"], "合成人 <同名>")
        self.assertNotIn(refs[2]["segment_id"], str(inventory))  # projection, not the source list
        self.assertNotIn("local-Synthetic",str(self.lookup(eligible)))
        self.assertEqual(self.lookup(eligible)["source"]["scope"],["track","microphone","g2"])
        for denied in (self.qa.member,self.qa.agent,{}):
            self.enroll(request[-1],headers=denied,status=401 if not denied else 404)
        other = self.wb.store.seed(synthetic=True)["members"][0]["token"]
        self.assertEqual(self.enroll(request[-1],headers={"Authorization":"Bearer "+other})["results"],
                         [{"state":"unavailable"}])

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires local macOS Core Audio")
    def test_real_archive_track_receipt_binds_selected_segment_and_is_host_only(self):
        def write_track(caf):
            with tempfile.TemporaryDirectory() as directory:
                wav = Path(directory) / "synth.wav"
                with wave.open(str(wav), "wb") as pcm:
                    pcm.setparams((1, 2, 48000, 0, "NONE", ""))
                    pcm.writeframes((b"\x70\x17" * 40 + b"\x90\xe8" * 40) * 2400)
                subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "LEF32", wav, caf], check=True)
        refs, _, _ = self.qa._archived_named_fixture(write_track=write_track, track_frames=192000)
        row = self.enroll(self.entry(refs[0], selected=True))["results"][0]
        prior = self.advance(row)
        self.assertNotIn("representation", prior["source"])
        job = (self.qa.mid, "track:microphone")
        self.assertEqual(self.wb.next_audio_archive(), job)
        self.wb.archive_recording(*job)
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.qa.mid)
        saved = meeting["recordings"][0]
        self.assertEqual(saved["archive_state"], "saved", saved.get("archive_error_code"))
        self.assertNotIn("raw_path", saved)
        actual = Path(meeting["output_root"]) / saved["path"]
        stat = actual.stat()
        identity = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
        self.assertEqual(saved["verified_track_archive"]["original_identity"], saved["closed_identity"])
        self.assertNotEqual(identity, saved["closed_identity"])
        self.assertNotIn("verified_track_archive", self.qa.call(self.qa.base + "/snapshot")["meeting"]["recordings"][0])
        self.assertNotIn("verified_track_archive", self.qa.call(self.qa.base + "/snapshot", headers=self.qa.member)["meeting"]["recordings"][0])
        claim = self.advance(row)
        self.assertEqual(claim["source"]["sealed_source"], prior["source"]["sealed_source"])
        self.assertEqual(claim["source"]["source_range"], [0, 1000])
        self.assertEqual(claim["source"]["representation"], {
            "kind": "verified_track_aac_v1", "recording_id": job[1], "source": "microphone",
            "epoch": "track", "identity": identity, "sample_rate": 48000, "channels": 1, "frames": 192000,
        })
        self.assertNotIn("path", str(claim))
        self.assertEqual(claim["source"]["archive_directory"], meeting["directory"])
        self.receipt(row, prior, "prepared", status=409)
        self.receipt(row, claim, "prepared")
        disabled = self.qa.enable(expected=1, enabled=False)
        self.assertEqual(disabled["state"], "off")
        self.receipt(row, claim, "activated", status=409)
        self.assertEqual(self.lookup(row)["state"], "cleanup_pending")

    def test_ordinary_legacy_archive_without_track_receipt_cannot_become_a_sample(self):
        refs, _, _ = self.qa._archived_named_fixture()
        # Old playable archives lack a single-track codec/identity receipt.
        # Preserve the ordinary archive behavior but do not admit it to a vault.
        with patch("live.recording_archive.encode_caf", side_effect=lambda _src, dst: dst.write_bytes(b"legacy fixture")):
            self.wb.archive_recording(self.qa.mid, "track:microphone")
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.qa.mid)
        saved = meeting["recordings"][0]
        self.assertEqual(saved["archive_state"], "saved")
        self.assertNotIn("verified_track_archive", saved)
        self.assertEqual(self.enroll(self.entry(refs[0], selected=True))["results"], [{"state": "needs_review"}])

    def test_native_receipt_must_follow_prepare_in_this_boot_and_not_generic_audio_token(self):
        refs, _, _ = self.qa._archived_named_fixture()
        row = self.enroll(self.entry(refs[0], selected=True))["results"][0]
        self.host(row["sample_id"],"claim",{"sample_version":1,"purpose":"store"},headers=self.qa.native,status=404)
        lease=self.advance(row)
        self.assertNotIn("path",str(lease))
        self.receipt(row,lease,"activated",status=409)
        self.receipt(row,lease,"prepared")
        self.wb.boot_id = "different-qa-boot"
        self.receipt(row,lease,"activated",status=409)
        self.finish(row)
        saved=self.lookup(row)
        self.assertEqual(saved["state"],"active")
        self.assertNotIn("lease",saved)
        self.assertFalse(self.qa.call(self.api)["profiles"][0]["matching_available"])

    def test_same_display_name_does_not_link_and_label_rename_does_not_reset_saved_sample(self):
        refs, _, _ = self.qa._archived_named_fixture()
        first, second = self.enroll(self.entry(refs[0],selected=True),self.entry(refs[2],selected=True))["results"]
        self.assertNotEqual(first["profile_id"],second["profile_id"])
        self.finish(first)
        self.qa.apply(self.qa.preview(refs[:1],label="同一人的新显示称呼"),"rename-profile-000001")
        self.assertEqual(self.lookup(first)["state"],"active")
        self.assertEqual(self.lookup(second)["state"],"waiting_vault")

    def test_matching_intersection_requires_independent_target_scope_and_expiry_is_irreversible(self):
        refs, _, _ = self.qa._archived_named_fixture()
        source = self.qa.mid
        target = self.fresh()
        basis_time = int(self.controller.now())
        row = self.enroll(self.entry(refs[0],mid=source,selected=True,consent={"proof_ref":"local-MatchAndLearnProof1",
                          "purposes":["enroll","match"],"match_meetings":[target],"expires_at":basis_time+60}))["results"][0]
        self.finish(row)
        def eligible():
            with self.wb.store.read_transaction() as db:
                return self.controller.eligible_inventory(db,self.agent,target)
        self.assertEqual(eligible(),[])
        blank=self.qa.call(self.qa.route+"profile-use")
        self.assertEqual(blank,{"version":0,"scope":"off","available":False,"may_enable":True})
        gate = self.qa.call(self.qa.route+"profile-use",{"enabled":True,"expected_version":0,
                            "participant_basis_ref":"local-IndependentPresence","expires_at":basis_time+60})
        self.assertFalse(gate["available"])
        self.assertEqual(self.qa.call(self.qa.route+"profile-use")["scope"],"recorded")
        self.assertEqual([p["sample_id"] for p in eligible()],[row["sample_id"]])
        pause=self.qa.call(self.api+"/"+row["profile_id"]+"/control",{"expected_profile_version":1,"action":"pause"})
        self.assertEqual(eligible(),[])
        self.qa.call(self.api+"/"+row["profile_id"]+"/control",{"expected_profile_version":pause["version"],"action":"resume"})
        self.assertEqual([p["sample_id"] for p in eligible()],[row["sample_id"]])
        self.controller.now=lambda: basis_time+70
        self.assertEqual(self.qa.call(self.qa.route+"profile-use")["scope"],"expired")
        self.assertEqual(eligible(),[])
        self.qa.call(self.api)
        self.assertEqual(self.lookup(row)["state"],"cleanup_pending")
        self.controller.now=lambda: basis_time+5
        self.assertEqual(eligible(),[])

    def test_delete_one_meeting_preserves_another_explicit_sample_for_same_profile(self):
        refs, _, _ = self.qa._archived_named_fixture()
        first_mid, first_base = self.qa.mid,self.qa.base
        first = self.enroll(self.entry(refs[0],selected=True))["results"][0]
        self.finish(first)
        # New session; the archived fixture independently enrolls this meeting.
        self.qa.mid=self.qa.call("/live/v2/meetings",{"title":"另一场合成","data_scope":"synthetic","permissions":{}},status=201)["id"]
        self.qa.base="/live/v2/meetings/"+self.qa.mid
        self.qa.route=self.qa.base+"/speaker-attribution/"
        self.qa.internal="/internal"+self.qa.route
        refs2, _, _ = self.qa._archived_named_fixture()
        second=self.enroll(self.entry(refs2[0],selected=True,profile_id=first["profile_id"],expected_profile_version=1))["results"][0]
        self.assertEqual(second["profile_id"],first["profile_id"])
        self.finish(second)
        deleted=self.qa.client.delete(first_base,json={"confirmation":first_mid},headers=self.qa.owner)
        self.assertEqual(deleted.status_code,200,deleted.json)
        self.assertEqual(self.lookup(first)["state"],"cleanup_pending")
        self.assertEqual(self.lookup(second)["state"],"active")
        # No key available; a failed cleanup cannot claim that bytes are gone.
        first["sample_version"]=2
        lease=self.advance(first,"remove")
        self.assertEqual(self.receipt(first,lease,"unavailable")["state"],"cleanup_pending")
        self.wb.recover()
        self.assertEqual(self.lookup(first)["state"],"cleanup_pending")
        lease=self.advance(first,"remove")
        self.assertEqual(self.receipt(first,lease,"removed")["state"],"removed")
        self.assertNotIn("consent",self.lookup(first))
        self.assertEqual(self.lookup(second)["state"],"active")

    def test_forget_fences_stale_vault_and_keeps_independent_manual_meeting_label(self):
        refs, _, _ = self.qa._archived_named_fixture()
        row = self.enroll(self.entry(refs[0],selected=True))["results"][0]
        lease=self.advance(row)
        self.receipt(row,lease,"prepared")
        result=self.qa.call(self.api+"/"+row["profile_id"]+"/control",{"expected_profile_version":1,"action":"forget_voice"})
        self.assertEqual(result["state"],"forgotten")
        self.assertEqual(result["samples"]["cleanup_pending"],1)
        self.receipt(row,lease,"activated",status=409)
        self.assertEqual(self.qa.view(refs[0])["items"][0]["state"],"confirmed")
        self.qa.call(self.api+"/"+row["profile_id"]+"/control",{"expected_profile_version":2,"action":"resume"},status=409)

    def test_identity_reassignment_freezes_previous_sample_but_pure_rename_preserves_it(self):
        refs, _, _ = self.qa._archived_named_fixture()
        row = self.enroll(self.entry(refs[0], selected=True))["results"][0]
        route = self.qa.base + "/speaker-evidence/link"
        base = {"expected_authorization_version": 1, "confirmed": True}
        first = self.qa.call(route, {**base, "reference": refs[0], "expected_attribution_version": 1,
                                    "create_person": True, "profile_id": row["profile_id"]})
        second = self.qa.call(route, {**base, "reference": refs[1], "expected_attribution_version": 1,
                                     "create_person": True})
        self.assertNotEqual(first["person_id"], second["person_id"])
        lease = self.advance(row)
        self.receipt(row, lease, "prepared")
        self.qa.apply(self.qa.preview(refs[:1], label="只改显示称呼"), "rename-live-sample-01")
        self.assertEqual(self.lookup(row)["state"], "prepared")
        self.qa.call(route, {**base, "reference": refs[0], "expected_attribution_version": 2,
                             "expected_link_version": 1, "person_id": second["person_id"]})
        self.receipt(row, lease, "activated", status=409)
        self.assertEqual(self.lookup(row)["state"], "cleanup_pending")

    def test_revocation_before_any_store_grant_needs_no_physical_receipt(self):
        refs, _, _ = self.qa._archived_named_fixture()
        not_started, in_flight = self.enroll(self.entry(refs[0], selected=True), self.entry(refs[2], selected=True))["results"]
        lease = self.advance(in_flight)
        never = self.qa.call(self.api + "/samples/" + not_started["sample_id"] + "/remove", {"expected_sample_version": 1})
        pending = self.qa.call(self.api + "/samples/" + in_flight["sample_id"] + "/remove", {"expected_sample_version": 1})
        self.assertEqual(never["state"], "removed")
        self.assertNotIn("source", self.lookup(not_started))
        self.assertEqual(pending["state"], "cleanup_pending")
        self.receipt(in_flight, lease, "prepared", status=409)
        self.host(not_started["sample_id"], "claim", {"sample_version": 2, "purpose": "remove"}, status=409)
        removal = self.host(in_flight["sample_id"], "claim", {"sample_version": 2, "purpose": "remove"})
        version = {**in_flight, "sample_version": 2}
        self.receipt(version, removal, "unavailable")
        self.assertEqual(self.lookup(in_flight)["state"], "cleanup_pending")

    def test_store_claim_token_is_never_returned_before_independent_commit(self):
        refs, _, _ = self.qa._archived_named_fixture()
        row = self.enroll(self.entry(refs[0], selected=True))["results"][0]
        fence = self.wb.store._speaker_restore_fence
        with patch.object(fence, "_write", side_effect=OSError("isolated authority sync refused")):
            failed = self.host(row["sample_id"], "claim", {"sample_version": 1, "purpose": "store"}, status=409)
            self.assertNotIn("lease", failed)
        self.assertIs(self.lookup(row)["vault_store_issued"], False)
        self.assertNotIn("vault_physical_version", self.lookup(row))
        removed = self.qa.call(self.api + "/samples/" + row["sample_id"] + "/remove", {"expected_sample_version": 1})
        self.assertEqual(removed["state"], "removed")
        self.assertEqual(self.lookup(row)["physical_cleanup"], "never_issued")

    def test_only_the_bound_host_can_attest_an_issued_allocation_was_absent(self):
        refs, _, _ = self.qa._archived_named_fixture()
        staged = self.enroll(self.entry(refs[0], selected=True))["results"][0]
        self.advance(staged)
        self.qa.call(self.api + "/samples/" + staged["sample_id"] + "/remove", {"expected_sample_version": 1})
        cleanup = self.host(staged["sample_id"], "claim", {"sample_version": 2, "purpose": "remove"})
        self.assertEqual(cleanup["physical_version"], 1)
        self.host(staged["sample_id"], "receipt", {"sample_version":2, "lease":cleanup["lease"],
                                                "outcome":"unallocated"}, headers=self.qa.native, status=404)
        version = {**staged, "sample_version": 2}
        self.receipt(version, cleanup, "unallocated")
        self.receipt(version, cleanup, "unallocated", status=409)
        self.assertEqual(self.lookup(staged)["state"], "removed")
        self.assertEqual(self.lookup(staged)["physical_cleanup"], "unallocated")
        self.assertNotIn("source", self.lookup(staged))

    def test_archived_match_consent_is_not_inherited_from_the_default_vault_fixture(self):
        refs, _, _ = self.qa._archived_named_fixture()
        original = self.qa.mid
        target = self.fresh()
        declined = self.enroll(self.entry(refs[0], selected=True, mid=original,
                               consent={"proof_ref":"local-ArbitraryArchivedScope",
                                        "purposes":["enroll","match_archived"],
                                        "match_meetings":[target], "expires_at":int(self.controller.now())+90}))
        self.assertEqual(declined["results"], [{"state":"needs_review"}])
        self.assertEqual(self.qa.call(self.api)["profiles"], [])

    def test_owner_can_distinguish_same_name_profiles_and_open_only_current_source_refs(self):
        refs, named, anonymous = self.qa._archived_named_fixture()
        plain = anonymous.read_bytes()
        a, b = self.enroll(*(self.entry(ref, selected=True) for ref in (refs[0], refs[2])))["results"]
        self.finish(a)
        self.finish(b)
        self.assertNotEqual(a["profile_id"], b["profile_id"])
        paths = [self.api + "/" + row["profile_id"] for row in (a,b)]
        for index, path in enumerate(paths):
            data = self.qa.call(path + "/details")
            self.assertEqual(data["display_name"], "合成人 <同名>")
            self.assertEqual(data["current_valid_sample_count"], 1)
            self.assertEqual(data["source_meeting_count"], 1)
            self.assertEqual(data["sources"][0]["source"]["reference"], refs[0 if index == 0 else 2])
            self.assertTrue(data["sources"][0]["expires_at"])
            self.assertEqual(data["sources"][0]["purposes"], ["enroll"])
            self.assertNotIn("path", str(data))
            self.assertNotIn("quote", str(data))
        settings = {"expected_identity_version": 0, "confirmed": True, "display_name": "合成同名",
                    "alias": "合成台账 A", "organization": "合成部门甲", "is_self": True}
        first = self.qa.call(paths[0] + "/identity", settings)
        second = self.qa.call(paths[1] + "/identity", {**settings,"alias":"合成台账 B","organization":"合成部门乙","is_self":False})
        self.assertNotEqual(first["identity"]["organization"], second["identity"]["organization"])
        self.assertEqual(first["identity_version"], 1)
        self.qa.call(paths[0] + "/identity", settings, status=409)
        self.qa.call(paths[0] + "/details", headers=self.qa.member, status=404)
        outsider = {"Authorization": "Bearer " + self.wb.store.seed(synthetic=True)["members"][0]["token"]}
        self.qa.call(paths[0] + "/details", headers=outsider, status=404)
        self.qa.call(paths[0] + "/control", {"expected_profile_version":1,"action":"pause"})
        self.assertEqual(self.qa.call(paths[0] + "/details")["state"], "paused")
        self.qa.call(paths[0] + "/control", {"expected_profile_version":2,"action":"forget_voice"})
        retired = self.qa.call(paths[0] + "/details")
        self.assertEqual(retired["state"], "forgotten")
        self.assertEqual(retired["identity"]["alias"], settings["alias"])
        self.assertEqual(retired["source_meeting_count"], 0)
        self.assertIsNone(retired["sources"][0]["source"])
        self.assertEqual(retired["sources"][0]["purposes"], [])
        self.assertNotIn(refs[0]["segment_id"], str(retired))
        new = self.qa.call(paths[0] + "/identity", {"expected_identity_version":1,"confirmed":True,"display_name":None})
        self.assertIsNone(new["identity"])
        self.assertIsNone(new["display_name"])
        self.assertEqual(new["identity_version"], 2)
        self.assertEqual(self.qa.call(paths[1] + "/details")["current_valid_sample_count"], 1)
        self.assertEqual(anonymous.read_bytes(), plain)
        self.assertEqual(self.qa.call(named)["state"], "not_generated")

    def test_production_registrar_does_not_accept_profile_service_enable_flag(self):
        separate=self.wb.store.path.with_name("normal-profile-check.sqlite3")
        prod=create_app(separate,{"WORKBENCH_SPEAKER_ATTRIBUTION_TEST":True,"WORKBENCH_SPEAKER_VAULT_TEST_TOKEN":"not-a-gate"})
        self.addCleanup(prod.extensions["workbench"].store.close)
        self.assertIsNone(getattr(prod.extensions["workbench"],"speaker_profiles",None))
        self.assertNotIn(self.api,{str(route) for route in prod.url_map.iter_rules()})


    def test_new_label_cannot_authorize_unsealed_source_then_remove_only_selected_sample(self):
        first, _ = self.qa._two_stable_speakers()
        self.qa.apply(self.qa.preview([first],label="未封口时的称呼"),"label-before-seal-01")
        self.assertEqual(self.enroll(self.entry(first,selected=True))["results"],[{"state":"needs_review"}])
        self.assertEqual(self.qa.call(self.api)["profiles"],[])
        self.qa.mid=self.qa.call("/live/v2/meetings",{"title":"合成已封口","data_scope":"synthetic","permissions":{}},status=201)["id"]
        self.qa.base="/live/v2/meetings/"+self.qa.mid
        self.qa.route=self.qa.base+"/speaker-attribution/"
        self.qa.internal="/internal"+self.qa.route
        refs, _, _ = self.qa._archived_named_fixture()
        first=self.enroll(self.entry(refs[0],selected=True))["results"][0]
        second=self.enroll(self.entry(refs[2],selected=True,profile_id=first["profile_id"],
                                      expected_profile_version=1))["results"][0]
        # Registering a second pending sample must not discard the first one.
        self.assertEqual(self.lookup(first)["state"],"waiting_vault")
        self.finish(first)
        self.finish(second)
        answer=self.qa.call(self.api+"/samples/"+first["sample_id"]+"/remove",{"expected_sample_version":1})
        self.assertEqual(answer["state"],"cleanup_pending")
        self.assertEqual(self.lookup(second)["state"],"active")
        self.assertEqual(self.qa.view(refs[0])["items"][0]["state"],"confirmed")


    def test_one_local_batch_write_error_does_not_drop_the_next_person(self):
        refs, _, _ = self.qa._archived_named_fixture()
        enroll = self.controller.enroll

        def one_failure(actor,item):
            if item.reference.segment_id==refs[0]["segment_id"]:
                raise OSError("simulation: this personal authorization did not save")
            return enroll(actor,item)

        with patch.object(self.controller,"enroll",side_effect=one_failure):
            results=self.enroll(self.entry(refs[0],selected=True),self.entry(refs[2],selected=True))["results"]
        self.assertEqual([r["state"] for r in results],["not_completed","waiting_vault"])
        self.assertEqual(len(self.qa.call(self.api)["profiles"]),1)


    def test_home_exposes_the_management_capability_only_to_a_synthetic_workspace_owner(self):
        own=self.qa.client.get("/live/v2/home",headers=self.qa.owner)
        self.assertTrue(own.json["capabilities"]["speaker_profiles_review"])
        self.assertNotIn("ETag",own.headers)
        self.assertNotIn("speaker_profiles_review",self.qa.call("/live/v2/home",headers=self.qa.member)["capabilities"])
        remote=self.qa.client.get("/live/v2/home",headers=self.qa.owner,environ_overrides={"REMOTE_ADDR":"192.0.2.20"})
        self.assertNotIn("speaker_profiles_review",remote.json["capabilities"])
        true_project=self.wb.store.seed()["members"][0]["token"]
        real_owner={"Authorization":"Bearer "+true_project}
        self.assertNotIn("speaker_profiles_review",self.qa.call("/live/v2/home",headers=real_owner)["capabilities"])
        self.qa.call(self.api,headers=real_owner,status=404)


    def test_enrollment_rechecks_snapshot_of_the_intended_person_and_permission(self):
        refs, _, _=self.qa._archived_named_fixture()
        stale=self.entry(refs[0],selected=True)
        self.qa.apply(self.qa.preview(refs[:1],label="另一个人工判断"),"late-enroll-0000001")
        bad_permission=self.entry(refs[1],selected=True,expected_authorization_version=2)
        missing=self.entry(refs[1],selected=True,expected_attribution_version=None)
        good=self.entry(refs[2],selected=True)
        self.assertEqual([row["state"] for row in self.enroll(stale,bad_permission,missing,good)["results"]],
                         ["needs_review","needs_review","needs_review","waiting_vault"])
        fresh=self.entry(refs[0],selected=True,expected_attribution_version=2)
        self.assertEqual(self.enroll(fresh)["results"][0]["state"],"waiting_vault")
