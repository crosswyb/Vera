"""A30: synthetic enrolled data remains removable after a normal closed restart."""
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from live.local_files import private_write
from live.speaker_cleanup import SAMPLE
from live.speaker_profiles import SpeakerProfiles
from live_api import create_app
from tests import test_speaker_attribution, test_speaker_profiles

ROOT = Path(__file__).resolve().parents[1]
REST = "/live/v2/speaker-cleanup"
NATIVE = "/internal" + REST


class CleanupTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        parent = Path("/private/tmp") if sys.platform == "darwin" else Path(tempfile.gettempdir()).resolve()
        # The native builder uses a 24-hex suffix. tempfile's default suffix
        # may contain underscores, intentionally disallowed by the App shell.
        self.workspace = parent / ("vera-speaker-app-qa-" + secrets.token_hex(12))
        self.workspace.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.workspace, True)
        suffix = self.workspace.name.removeprefix("vera-speaker-app-qa-")
        self.authority = self.workspace.with_name("vera-speaker-authority-qa-" + suffix)
        self.reading = self.workspace.with_name("vera-speaker-reading-qa-" + suffix)
        self.vault = self.workspace.with_name("vera-speaker-vault-qa-" + suffix)
        for folder in (self.authority, self.reading, self.vault):
            self.addCleanup(shutil.rmtree, folder, True)
        for leaf in ("state","meetings","home","tmp"):
            (self.workspace / leaf).mkdir(mode=0o700)
        self.database = self.workspace / "state" / "workbench.sqlite3"
        self.roots = {"WORKBENCH_SPEAKER_AUTHORITY_ROOT": self.authority,
                      "WORKBENCH_SPEAKER_READING_ROOT": self.reading,
                      "WORKBENCH_SPEAKER_BACKUP_ROOT": self.workspace,
                      "WORKBENCH_ROOT": self.workspace / "meetings"}
        private_write(self.workspace / ".vera-speaker-qa-v1", "1" * 40 + "\n")
        self.app = create_app(self.database, {**self.roots, "TESTING": True,
            "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True, "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            "WORKBENCH_SPEECH_TOKEN": "synthetic-other-audio-token",
            "WORKBENCH_SPEAKER_TEST_TOKEN": "synthetic-speaker-host-token",
            "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": "synthetic-vault-host-token"})
        self.wb = self.app.extensions["workbench"]
        self.database.chmod(0o600)
        self.addCleanup(self.wb.store.close)
        creds = self.wb.store.seed(synthetic=True)
        private_write(self.workspace / "state" / "credentials.json", json.dumps(creds))
        self.project = self.wb.store.authenticate(creds["members"][0]["token"])["project_id"]
        self.owner_id = creds["members"][0]["id"]
        self.tokens = {m["role"]: m["token"] for m in creds["members"]}
        self.helper = test_speaker_attribution.AttributionTest()
        self.helper.client, self.helper.wb = self.app.test_client(), self.wb
        for role in ("owner", "member", "agent"):
            setattr(self.helper, role, {"Authorization": "Bearer " + self.tokens[role]})
        self.helper.native = {**self.helper.agent, "X-Vera-Speaker-Token": "synthetic-speaker-host-token"}
        self.helper.speech = {**self.helper.agent, "X-ZSJH-Speech-Token": "synthetic-other-audio-token"}
        self.profile_test = test_speaker_profiles.SpeakerProfilesTest()
        self.profile_test.qa, self.profile_test.controller = self.helper, self.wb.speaker_profiles
        self.profile_test.api = "/live/v2/speaker-profiles"
        self.profile_test.vault_headers = {**self.helper.agent, "X-Vera-Speaker-Vault-Token": "synthetic-vault-host-token"}

    def new_archive(self, *, executable=None, create_vault=False):
        result = self.helper.call("/live/v2/meetings", {"title":"範例", "data_scope":"synthetic", "permissions":{}}, status=201)
        mid = self.helper.mid = result["id"]
        self.helper.base = "/live/v2/meetings/" + mid
        self.helper.route = self.helper.base + "/speaker-attribution/"
        self.helper.internal = "/internal" + self.helper.route
        refs, route, anonymous = self.helper._archived_named_fixture()
        generated = self.helper.call(route, {"expected_authorization_version":1})
        filename = self.reading / generated["filename"]
        self.assertTrue(filename.exists())
        row = self.profile_test.enroll(self.profile_test.entry(refs[0], selected=True))["results"][0]
        lease = self.profile_test.advance(row)
        if executable:
            answer = self.native(executable, mode="seed", project=self.project, owner=self.owner_id,
                                 profile=row["profile_id"], sample=row["sample_id"], version=row["sample_version"],
                                 create=create_vault)
            self.assertEqual(answer, "seeded")
        self.profile_test.receipt(row, lease, "prepared")
        self.profile_test.receipt(row, lease, "activated")
        return mid, row, filename, anonymous

    def native(self, tool, **fields):
        run = subprocess.run([tool], input=json.dumps(dict(workspace=str(self.workspace), **fields)),
                             check=True, text=True, capture_output=True, timeout=12)
        return run.stdout.strip()

    def normal(self):
        self.wb.store.close()
        token = self.cleanup_token = secrets.token_urlsafe(32)
        app = create_app(self.database, {**self.roots, "WORKBENCH_SPEAKER_CLEANUP_TOKEN": token})
        self.addCleanup(app.extensions["live_store"].close)
        self.assertFalse(app.testing)
        self.assertNotIn("speaker_attribution_synthetic", app.extensions)
        self.assertFalse(hasattr(app.extensions["workbench"], "speaker_profiles"))
        self.assertFalse(hasattr(app.extensions["workbench"], "speaker_named_reading"))
        return app

    def test_closed_revoke_is_delete_only_and_one_meeting_does_not_touch_the_other(self):
        mid, row, html, anonymous = self.new_archive()
        other, other_row, other_html, _ = self.new_archive()
        original_bytes = anonymous.read_bytes()
        with patch.object(SpeakerProfiles, "_source", side_effect=AssertionError("must not read or render source audio")), \
             patch.object(SpeakerProfiles, "eligible_inventory", side_effect=AssertionError("must not read inventory")), \
             patch("live.speaker_named_reading.SpeakerNamedReading._snapshot", side_effect=AssertionError("must not read names")):
            app = self.normal()
            c, owner = app.test_client(), self.helper.owner
            for endpoint in ("/live/v2/home", f"/live/v2/meetings/{mid}/snapshot"):
                local_etag = None
                for who, env in ((owner, {}), (self.helper.member, {}), (owner, {"REMOTE_ADDR":"192.0.2.1"})):
                    actual = c.get(endpoint, headers=who, environ_overrides=env)
                    self.assertEqual(actual.status_code, 200)
                    if who == owner and not env:
                        self.assertTrue(actual.json["capabilities"]["speaker_cleanup_available"])
                        local_etag = actual.headers.get("ETag")
                        self.assertTrue(local_etag)
                        self.assertEqual(actual.headers["Cache-Control"], "no-store")
                        revalidated = c.get(endpoint, headers={**who, "If-None-Match": local_etag}, environ_overrides=env)
                        self.assertEqual(revalidated.status_code, 304)
                        self.assertEqual(revalidated.headers["Cache-Control"], "no-store")
                    else:
                        self.assertNotIn("speaker_cleanup_available", actual.json["capabilities"])
                        self.assertNotEqual(actual.headers.get("ETag"), local_etag)
                        cross = c.get(endpoint, headers={**who, "If-None-Match": local_etag}, environ_overrides=env)
                        self.assertEqual(cross.status_code, 200)
                        self.assertNotIn("speaker_cleanup_available", cross.json["capabilities"])
                    self.assertNotIn("speaker_profiles_review", actual.json["capabilities"])
            self.assertEqual(c.get(f"/live/v2/meetings/{mid}/speaker-cleanup", headers=owner).json["state"], "can_revoke")
            self.assertEqual(c.get(REST, headers=self.helper.member).status_code, 404)
            self.assertEqual(c.get(REST, headers=owner, environ_overrides={"REMOTE_ADDR":"192.0.2.1"}).status_code, 404)
            self.assertEqual(c.get(f"/live/v2/meetings/{mid}/speaker-attribution/named-reading",
                                   headers=owner).status_code, 404)
            response = c.post(f"/live/v2/meetings/{mid}/speaker-cleanup/revoke", json={"expected_version":1}, headers=owner)
            self.assertEqual(response.json, {"state":"cleanup_pending","version":2,"authorization":"off",
                                             "pending_readings":0,"pending_samples":1})
            self.assertFalse(html.exists())
            self.assertEqual(anonymous.read_bytes(), original_bytes)
            self.assertTrue(other_html.exists())
            self.assertEqual(c.get(f"/live/v2/meetings/{other}/speaker-cleanup", headers=owner).json["state"], "can_revoke")
            self.assertNotIn("合成人", json.dumps(c.get(REST, headers=owner).json, ensure_ascii=False))
            old = c.get(NATIVE+"/pending", headers=self.profile_test.vault_headers)
            self.assertEqual(old.status_code, 404)
            headers = {**self.helper.agent,"X-Vera-Speaker-Cleanup-Token":self.cleanup_token}
            pending = c.get(NATIVE+"/pending", headers=headers).json["items"]
            self.assertEqual({item["sample_id"] for item in pending}, {row["sample_id"]})
            endpoint = NATIVE + "/samples/" + row["sample_id"]
            self.assertEqual(c.post(endpoint+"/claim", headers=headers, json={
                "sample_version":2,"purpose":"store"}).status_code, 400)
            claim = c.post(endpoint+"/claim", headers=headers, json={"sample_version":2,"purpose":"remove"}).json
            self.assertEqual(set(claim), {"sample_id","profile_id","sample_version","physical_version","purpose","lease"})
            self.assertEqual(c.post(endpoint+"/receipt", headers=headers, json={"sample_version":2,
                "lease":claim["lease"],"outcome":"unavailable"}).json["state"], "cleanup_pending")
            with app.extensions["live_store"].read_transaction() as db:
                other_sample = app.extensions["live_store"]._get(db, SAMPLE, other_row["sample_id"])
                self.assertEqual(other_sample["state"], "active")

    def test_untrusted_checkpoint_blocks_only_affected_deletion_and_off_owner_retry(self):
        mid, _, html, _ = self.new_archive()
        anon = self.helper.call("/live/v2/meetings", {"title":"匿名","data_scope":"synthetic","permissions":{}},
                                status=201)["id"]
        parked = self.authority.with_name(self.authority.name+"-parked")
        self.addCleanup(shutil.rmtree, parked, True)
        self.authority.rename(parked)
        app = self.normal()
        c, owner = app.test_client(), self.helper.owner
        self.assertEqual(c.get(REST, headers=owner).json["reason"], "checkpoint_unavailable")
        self.assertTrue(c.get(f"/live/v2/meetings/{mid}/snapshot", headers=owner).json["capabilities"]["speaker_cleanup_available"])
        self.assertNotIn("speaker_cleanup_available", c.get(f"/live/v2/meetings/{anon}/snapshot", headers=owner).json["capabilities"])
        self.assertEqual(c.get(f"/live/v2/meetings/{anon}/speaker-cleanup",headers=owner).status_code,404)
        failed = c.delete(f"/live/v2/meetings/{mid}", json={"confirmation":mid}, headers=owner)
        self.assertEqual(failed.status_code, 409)
        self.assertEqual(failed.json["state"], "cleanup_pending")
        self.assertTrue(html.exists())
        unrelated = c.delete(f"/live/v2/meetings/{anon}", json={"confirmation":anon}, headers=owner)
        self.assertTrue(unrelated.json["deleted"])
        parked.rename(self.authority)
        retry = c.delete(f"/live/v2/meetings/{mid}", json={"confirmation":mid}, headers=owner).json
        self.assertTrue(retry["deleted"])
        self.assertTrue(retry["speaker_cleanup_pending"])
        self.assertFalse(html.exists())

    @unittest.skipUnless(os.getenv("VERA_CLEANUP_TEST_EXECUTABLE"), "compile the no-model Swift harness for A30")
    def test_real_ciphertext_removed_on_normal_cli_boot_without_model_or_key(self):
        exe = os.environ["VERA_CLEANUP_TEST_EXECUTABLE"]
        self.vault.mkdir(mode=0o700)
        mid, row, html, anon = self.new_archive(executable=exe, create_vault=True)
        assisted, another, their_html, _ = self.new_archive(executable=exe)
        third, untouched, other_html, _ = self.new_archive(executable=exe)
        original = anon.read_bytes()
        self.assertEqual(len(list(self.vault.glob("*/*.vsc"))), 3)
        self.wb.store.close()  # actual new interpreter, backend boot and cleanup capability
        env = {"HOME":str(self.workspace/"home"), "TMPDIR":str(self.workspace/"tmp"),
               "PATH":"/usr/bin:/bin:/usr/sbin:/sbin"}
        process = subprocess.Popen([sys.executable, "-m", "live.workbench_cli", "serve",
            "--state-dir", str(self.workspace/"state"), "--output-root", str(self.workspace/"meetings"),
            "--desktop", "--port", "0", "--existing-speaker-cleanup"], cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([process.stdout],[],[],12)[0], "backend handshake timeout")
            first_line = process.stdout.readline()
            self.assertTrue(first_line, "cleanup-only backend exited before readiness")
            ready = json.loads(first_line)
            self.assertIsNone(ready["speech_token"])
            opener = build_opener(ProxyHandler({}))
            def call(path, payload=None, *, method=None, status=200):
                body = json.dumps(payload).encode() if payload is not None else None
                req = Request(f'http://127.0.0.1:{ready["port"]}'+path, data=body, method=method, headers={
                    "Content-Type":"application/json", "Authorization":"Bearer "+ready["owner_token"]})
                try:
                    with opener.open(req, timeout=5) as response:
                        self.assertEqual(response.status, status)
                        return json.loads(response.read())
                except HTTPError as exc:
                    self.assertEqual(exc.code, status)
                    return json.loads(exc.read())
            call(f"/live/v2/meetings/{mid}/speaker-attribution/named-reading", status=404)
            self.assertEqual(call(f"/live/v2/meetings/{mid}/speaker-cleanup/revoke", {"expected_version":1})["state"],
                             "cleanup_pending")
            reply = call(f"/live/v2/meetings/{assisted}", {"confirmation":assisted}, method="DELETE")
            self.assertTrue(reply["deleted"] and reply["speaker_cleanup_pending"])
            self.assertTrue(other_html.exists() and not html.exists() and not their_html.exists())
            self.assertEqual(anon.read_bytes(), original)
            mount = self.vault.with_name(self.vault.name+"-offline")
            self.addCleanup(shutil.rmtree, mount, True)
            self.vault.rename(mount)
            arguments = dict(mode="cleanup", port=ready["port"], agent=ready["agent_token"], token=ready["speaker_cleanup_token"])
            self.assertEqual(self.native(exe, **arguments), "0")
            self.assertEqual(call(REST)["state"], "cleanup_pending")
            mount.rename(self.vault)
            self.assertEqual(self.native(exe, **arguments), "2")
            self.assertEqual(self.native(exe, **arguments), "0")
            remaining = list(self.vault.glob("*/*.vsc"))
            self.assertEqual(len(remaining), 1)
            self.assertIn(untouched["sample_id"].upper(), remaining[0].name.replace("-", ""))
            self.assertEqual(call(REST)["samples"], [{"id":untouched["sample_id"],"state":"active","version":1}])
            self.assertEqual(call(f"/live/v2/meetings/{third}/speaker-cleanup")["state"], "can_revoke")
        finally:
            process.terminate()
            process.communicate(timeout=10)
