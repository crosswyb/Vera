"""Exercise the real synthetic Flask API against a native encrypted vault.

Only opaque fixture references and auth headers cross HTTP. The Swift worker
generates and seals its test-only sample itself; this harness never receives it.
"""
from pathlib import Path
import json
import math
import wave
from array import array
import socketserver
import subprocess
import sys
import tempfile
import threading
import uuid

from flask import request
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler
from tests.test_speaker_profiles import SpeakerProfilesTest
from live.speaker_profiles import SourceWithdrawal


def main(executable, graphs=None):
    fixture = SpeakerProfilesTest()
    fixture.setUp()

    def new_fixture_id():
        return str(uuid.uuid4()).upper()

    try:
        app = fixture.qa.app
        pending_withdrawal = set()
        pending_restart = set()

        def change_authority_during_activation():
            if not request.path.endswith("/receipt"):
                return None
            obj = request.get_json(silent=True) or {}
            sample = request.path.split("/")[-2]
            if obj.get("outcome") == "activated" and sample in pending_restart:
                pending_restart.remove(sample)
                fixture.wb.boot_id = "reopened-" + uuid.uuid4().hex
            if obj.get("outcome") == "activated" and sample in pending_withdrawal:
                pending_withdrawal.remove(sample)
                # The consent owner withdraws before the host receipt reaches
                # the server transaction, unlike a synthetic successful receipt.
                fixture.controller.remove_source(
                    fixture.owner, sample, SourceWithdrawal(expected_sample_version=obj["sample_version"])
                )
            return None

        # The unit harness already initialized its private fixture through a
        # test client, so append the test-only callback before admitting HTTP.
        app.before_request_funcs.setdefault(None, []).append(change_authority_during_activation)

        class QuietFixtureRequests(WSGIRequestHandler):
            def log_request(self, *args, **kwargs):
                pass

        class LoopbackThreadedWSGIServer(ThreadedWSGIServer):
            def server_bind(self):
                # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
                socketserver.TCPServer.server_bind(self)
                self.server_name = "127.0.0.1"
                self.server_port = self.server_address[1]

        server = LoopbackThreadedWSGIServer("127.0.0.1", 0, app, QuietFixtureRequests)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="vera-speaker-vault-wire-") as temporary:
                vault = Path(temporary) / "vault"
                vault.mkdir(mode=0o700)
                fixed = {
                    "port": server.server_port, "root": str(vault),
                    "agent": fixture.qa.agent["Authorization"].removeprefix("Bearer "),
                    "vaultToken": fixture.vault_headers["X-Vera-Speaker-Vault-Token"],
                    "project": new_fixture_id(), "owner": new_fixture_id(),
                    "domain": new_fixture_id(), "model": new_fixture_id(),
                }
                refs, _, _ = fixture.qa._archived_named_fixture()
                first, second = fixture.enroll(
                    fixture.entry(refs[0], selected=True), fixture.entry(refs[2], selected=True)
                )["results"]

                def launch(row, state, *, create=False, remove=False, verify=False, reject=False, wrong=False,
                           selected=None, model=None):
                    command = {
                        **fixed, "profile": row["profile_id"], "sample": row["sample_id"],
                        "sampleVersion": row["sample_version"] if not remove else row["sample_version"] + 1,
                        "physicalVersion": row["sample_version"], "create": create, "verify": verify,
                        "operation": "remove" if remove else "store",
                    }
                    if model:
                        command["model"] = model
                    if selected is not None:
                        command["selected"] = selected
                    if wrong:
                        command["vaultToken"] = fixture.qa.speech["X-ZSJH-Speech-Token"]
                    result = subprocess.run(
                        [executable], input=json.dumps(command), stdout=subprocess.PIPE,
                        text=True, timeout=15, check=False,
                    )
                    assert result.returncode == (4 if reject else 0), (result.returncode, result.stdout)
                    assert result.stdout.strip() == state, result.stdout

                # A generic existing ASR credential must not open the vault.
                launch(first, "unavailable", create=True, reject=True, wrong=True)
                assert not list(vault.iterdir()), "failed claim touched local storage"
                pending_restart.add(first["sample_id"])
                launch(first, "stale", create=True, reject=True)
                assert fixture.lookup(first)["state"] == "prepared"
                committed = list(vault.rglob("*.vsc"))
                assert len(committed) == 1 and committed[0].stat().st_size == 156
                existing = committed[0].stat().st_ino
                launch(first, "active", verify=True)
                assert fixture.lookup(first)["state"] == "active"
                assert committed[0].stat().st_ino == existing, "reconciliation must not rewrite ciphertext"
                pending_withdrawal.add(second["sample_id"])
                launch(second, "stale", reject=True)
                assert fixture.lookup(second)["state"] == "cleanup_pending"
                assert len(list(vault.rglob("*.vsc"))) == 2, "late receipt shouldn't hide local cleanup"
                launch(second, "removed", remove=True)
                assert fixture.lookup(second)["state"] == "removed"
                assert fixture.lookup(first)["state"] == "active"
                assert list(vault.rglob("*.vsc")) == committed
                fixture.controller.remove_source(fixture.owner, first["sample_id"],
                                                 SourceWithdrawal(expected_sample_version=first["sample_version"]))
                launch(first, "removed", remove=True)
                assert fixture.lookup(first)["state"] == "removed"
                assert not list(vault.rglob("*.vsc")), "ciphertext must be gone before receipt"
                assert len(list(vault.rglob("*.receipt"))) == 2, "native reconciliation tombstones retained"
                print("PASS: synthetic Flask vault claim and durable AES-GCM file; new boot fenced old activation, "
                      "reopen reconciled without rewriting, withdrawal fenced late activation, and targeted cleanup "
                      "completed without key access.")
                if graphs:
                    fixture.fresh()
                    fixture.qa.start()
                    segments = fixture.qa.session()
                    # Only 1–5 s is selected, with deliberately different
                    # synthetic audio on the unselected edges.
                    ref, _ = fixture.qa.event(sid="authorized", start=1000, end=5000, text="合成已选片段。")
                    fixture.qa.window(segments["lease"], start=1000, end=5000, ranges=[
                        {"quality":"speech", "anonymous_group":"g1", "start_ms":1000, "end_ms":5000},
                    ])
                    fixture.qa.apply(fixture.qa.preview([ref], label="合成甲"), "selected-embedding-001")
                    with fixture.wb.store.read_transaction() as db:
                        meeting = fixture.wb.store._get(db, "wb_meeting", fixture.qa.mid)
                        recording = Path(meeting["output_root"]) / meeting["recordings"][0]["path"]
                    recording.parent.chmod(0o700)
                    plain_fixture = Path(temporary) / "generated-clip.wav"
                    with wave.open(str(plain_fixture), "wb") as target:
                        target.setnchannels(1)
                        target.setsampwidth(2)
                        target.setframerate(16000)
                        target.writeframes(array("h", (
                            (10000 if index % 2 else -10000) if index < 16000 or index >= 80000 else
                            int(6500 * math.sin(2 * math.pi * 229 * index / 16000) *
                                (0.6 + 0.15 * math.sin(index / 1240))) for index in range(96000)
                        )).tobytes())
                    # Registration names CAF: convert the native laboratory
                    # source to the real container instead of renaming WAV.
                    subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "LEI16",
                                    str(plain_fixture), str(recording)], check=True, timeout=15)
                    recording.chmod(0o600)
                    for seq, kind, extra in [
                        (8, "audio.recording", {"state":"saved", "frames_received":96000, "audio_end_ms":6000}),
                        (9, "audio.status", {"state":"stopped"}),
                    ]:
                        fixture.qa.call("/internal"+fixture.qa.base+"/audio-events",
                            {"meeting_id":fixture.qa.mid,"capture_epoch":"track","source":"microphone",
                             "stream_id":"microphone-track","seq":seq,"type":kind,
                             "occurred_at":"2026-12-21T09:00:00Z", **extra}, headers=fixture.qa.agent)
                    fixture.qa.call(fixture.qa.base+"/capture/finish",
                                    {"capture_epoch":"track", "saved":True}, headers=fixture.qa.speech)
                    fixture.qa.call(fixture.qa.base+"/controls", {"action":"end"})
                    row = fixture.enroll(fixture.entry(ref,selected=True))["results"][0]
                    assert row["state"] == "waiting_vault", row
                    selected_source = fixture.lookup(row)["source"]
                    ident = recording.stat()
                    proof = {
                        "directory":str(recording.parent), "leaf":recording.name, "size":ident.st_size,
                        "device":ident.st_dev, "inode":ident.st_ino, "modifiedSeconds":ident.st_mtime_ns//10**9,
                        "modifiedNanoseconds":ident.st_mtime_ns%10**9, "sealedSource":selected_source["sealed_source"],
                        "meetingID":selected_source["meeting_id"], "segmentID":selected_source["segment_id"],
                        "revision":selected_source["revision"], "consentVersion":selected_source["grant"],
                        "startMS":selected_source["source_range"][0],"endMS":selected_source["source_range"][1],
                        "graphs":graphs,
                    }
                    model = "7E73EA30-9970-6A21-CF06-E478C4440D1E"
                    launch(row, "active", selected=proof, model=model)
                    assert fixture.lookup(row)["state"] == "active"
                    assert [p.stat().st_size for p in vault.rglob("*.vsc")] == [1052], "native CoreML result sealed"
                    fixture.controller.remove_source(fixture.owner,row["sample_id"],
                                                     SourceWithdrawal(expected_sample_version=row["sample_version"]))
                    launch(row, "removed", remove=True, model=model)
                    assert fixture.lookup(row)["state"] == "removed"
                    assert not list(vault.rglob("*.vsc"))
                    print("PASS: confirmed selected 4s native PCM track → pinned FBank/Embed → sealed 256-float template → scoped activation and cleanup.")

        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main(sys.argv[1],sys.argv[2] if len(sys.argv)>2 else None)
