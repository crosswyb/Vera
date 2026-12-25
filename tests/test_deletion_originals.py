"""Approved local-save flow with a synthetic generated original; no service calls."""
import hashlib
import io
import os
import tempfile
import wave
import unittest
from pathlib import Path
from unittest.mock import patch

from live.workbench_contracts import NewMeeting
from live_api import create_app


class DeletedOriginalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.state = root / "state"
        self.save_dir = root / "chosen"
        self.save_dir.mkdir()
        self.app = create_app(self.state / "state.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": root / "meetings", "WORKBENCH_SPEECH_TOKEN": "synthetic-native",
        })
        self.wb = self.app.extensions["workbench"]
        store = self.wb.store
        members = store.seed(fixture=True)["members"]
        self.owner = store.authenticate(members[0]["token"])
        self.mid = self.wb.create(self.owner, NewMeeting(
            title="合成源", input_kind="audio_file", data_scope="synthetic"))["id"]
        self.auth = {"Authorization": "Bearer " + members[0]["token"], "X-ZSJH-Speech-Token": "synthetic-native"}
        self.member = {**self.auth, "Authorization": "Bearer " + members[1]["token"]}
        self.client = self.app.test_client()
        self.base = f"/live/v2/meetings/{self.mid}"
        self.output = self.save_dir / "synthetic-output.wav"
        self.audio = io.BytesIO()
        with wave.open(self.audio, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x00\x01" * 160)
        self.data = self.audio.getvalue()
        self.sha = hashlib.sha256(self.data).hexdigest()
        with store.transaction() as db:
            m = store._get(db, "wb_meeting", self.mid)
            relative = m["directory"] + "/01-原始音频-original-fixture.wav"
            self.original = self.wb.writer_for(m).path(relative)
            self.original.write_bytes(self.data)
            (self.original.parent / "未登记录音.wav").write_bytes(self.data)
            m["audio_import"] = {"import_id": "original-fixture", "state": "completed",
                                 "original_state": "saved", "original_path": relative, "audio_digest": self.sha}
            self.wb._save(db, m)

    def post(self, suffix="", body=None, headers=None, **options):
        return self.client.post(f"{self.base}/deletion-originals{suffix}",
                                headers=self.auth if headers is None else headers, json=body or {}, **options)

    def leaving_failed(self):
        with patch("live.workbench.shutil.rmtree", side_effect=PermissionError("synthetic local refusal")):
            response = self.client.delete(self.base, headers=self.auth, json={"confirmation": self.mid})
        self.assertEqual(response.status_code, 409)

    def choice(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        item, = response.json["items"]
        self.assertEqual(set(item), {"ticket", "source", "extension", "frames", "bytes"})
        self.assertEqual(item["bytes"], len(self.data))
        self.assertEqual(item["source"], "file")
        return item["ticket"]

    def transfer(self, token, target=None):
        return self.post("/transfer", {"ticket": token, "destination": str(target or self.output)})

    def commit(self, token, sha=None):
        return self.post("/commit", {"ticket": token, "sha256": sha or self.sha})

    def test_native_owner_and_failed_state_required_and_preview_never_writes(self):
        self.assertEqual(self.post().status_code, 409)
        self.leaving_failed()
        self.assertEqual(self.post(headers={"Authorization": self.auth["Authorization"]}).status_code, 403)
        self.assertEqual(self.post(headers=self.member).status_code, 403)
        self.assertEqual(self.post(environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
        self.choice()  # A canceled save panel only ever reaches this step.
        self.assertEqual(list(self.save_dir.iterdir()), [])
        self.assertEqual(self.original.read_bytes(), self.data)
        self.assertEqual(self.client.get(self.base + "/snapshot", headers=self.auth).status_code, 409)

    def test_single_success_and_retry_still_deletes_original_no_auto_backup(self):
        self.leaving_failed()
        token = self.choice()
        response = self.transfer(token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.data)
        self.assertEqual(self.commit(token, "0" * 64).status_code, 409)
        self.assertEqual(self.commit(token).json, {"authorized": True})
        self.assertEqual(self.commit(token).status_code, 409)
        self.assertEqual(self.transfer(token).status_code, 409)
        self.assertFalse(self.output.exists())  # Server authorizes; only Native publishes.
        self.assertEqual(self.wb.deletion_preview(self.owner, self.mid)["state"], "delete_failed")
        self.assertTrue(self.wb.delete_meeting(self.owner, self.mid, self.mid)["deleted"])
        self.assertFalse(self.original.exists())

    def test_retry_wins_before_last_confirmation(self):
        self.leaving_failed()
        token = self.choice()
        self.assertEqual(self.transfer(token).data, self.data)
        self.assertTrue(self.wb.delete_meeting(self.owner, self.mid, self.mid)["deleted"])
        self.assertIn(self.commit(token).status_code, {404, 409})
        self.assertEqual(list(self.save_dir.iterdir()), [])

    def test_file_identity_changes_after_selection_invalidate_publication(self):
        self.leaving_failed()
        token = self.choice()
        self.assertEqual(self.transfer(token).data, self.data)
        self.original.write_bytes(self.data + b"\x00\x00")
        self.assertEqual(self.commit(token).status_code, 409)
        self.assertFalse(self.output.exists())

    def test_protected_roots_no_overwrite_and_expiration(self):
        self.leaving_failed()
        token = self.choice()
        for blocked in (self.original, self.original.with_name("new.wav"), self.state / "new.wav"):
            self.assertEqual(self.transfer(token, blocked).status_code, 409)
        self.output.write_bytes(b"existing")
        self.assertEqual(self.transfer(token).status_code, 409)
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.output.unlink()
        with patch("live.deletion_originals.TTL", -1):
            expired = self.choice()
        self.assertEqual(self.transfer(expired).status_code, 409)
        self.assertFalse(self.output.exists())

    def test_missing_registered_file_is_not_substituted_with_other_filename(self):
        self.leaving_failed()
        self.original.unlink()
        self.assertEqual(self.post().json, {"items": []})
        self.assertFalse(self.output.exists())

    def test_receipt_does_not_survive_a_current_permission_change(self):
        self.leaving_failed()
        token = self.choice()
        self.assertEqual(self.transfer(token).data, self.data)
        with self.wb.store.transaction() as db:
            member = self.wb.store._get(db, "member", self.owner["id"])
            member["role"] = "member"
            self.wb.store._put(db, "member", member["id"], member)
        self.assertEqual(self.commit(token).status_code, 403)
        self.assertFalse(self.output.exists())

    def test_ctime_metadata_touch_and_apfs_st_dev_drift_preserve_verified_originals(self):
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            mic_rel = m["directory"] + "/01-原始音频-microphone-ep1.caf"
            mic_path = self.wb.writer_for(m).path(mic_rel)
            mic_path.write_bytes(self.data)
            mic_st = mic_path.lstat()
            m["recordings"] = [{
                "id": "rec-ep1",
                "epoch": "ep1",
                "source": "microphone",
                "state": "saved",
                "frames_received": 160,
                "path": mic_rel,
                "closed_identity": [mic_st.st_dev ^ 3, mic_st.st_ino, mic_st.st_size, mic_st.st_mtime_ns],
            }]
            self.wb._save(db, m)

        self.leaving_failed()
        listed = self.post()
        self.assertEqual(listed.status_code, 200)
        by_source = {item["source"]: item["ticket"] for item in listed.json["items"]}
        self.assertEqual(set(by_source), {"file", "microphone"})

        # Metadata-only chmod advances st_ctime_ns on macOS without altering bytes or st_mtime_ns.
        before_st = self.original.lstat()
        os.chmod(self.original, 0o644)
        os.chmod(self.original, 0o600)
        after_st = self.original.lstat()
        self.assertEqual(after_st.st_mtime_ns, before_st.st_mtime_ns)
        self.assertGreaterEqual(after_st.st_ctime_ns, before_st.st_ctime_ns)

        file_transfer = self.transfer(by_source["file"])
        self.assertEqual(file_transfer.status_code, 200)
        self.assertEqual(file_transfer.data, self.data)
        os.chmod(self.original, 0o644)
        os.chmod(self.original, 0o600)
        self.assertEqual(self.commit(by_source["file"]).json, {"authorized": True})

        # Persisted closed_identity with rebooted APFS st_dev still transfers and commits.
        mic_out = self.save_dir / "synthetic-mic.caf"
        mic_transfer = self.transfer(by_source["microphone"], mic_out)
        self.assertEqual(mic_transfer.status_code, 200)
        self.assertEqual(mic_transfer.data, self.data)
        self.assertEqual(self.commit(by_source["microphone"]).json, {"authorized": True})

        # Inode mismatch on persisted closed_identity still fails closed.
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m["recordings"][0]["closed_identity"][1] += 1
            self.wb._save(db, m)
        relisted = self.post().json["items"]
        self.assertEqual([item["source"] for item in relisted], ["file"])
