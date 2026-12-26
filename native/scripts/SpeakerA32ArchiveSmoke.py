"""Actual stored mono CAF -> Vera archive -> persisted AAC cut receipt.

Only native helpers create/read waveform data. This driver uses ordinary
synthetic recording registration, archive workers, and vault claim metadata.
"""
from pathlib import Path
import json
import socketserver
import subprocess
import sys
import tempfile
import threading
import uuid

from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler
from live.speaker_profiles import SourceWithdrawal
from tests.test_speaker_profiles import SpeakerProfilesTest


def main(executable, vault_executable, models=None):
    fixture = SpeakerProfilesTest()
    fixture.setUp()

    def native(data):
        run = subprocess.run([executable], input=json.dumps(data), check=True, text=True,
                             stdout=subprocess.PIPE, timeout=30)
        return json.loads(run.stdout) if run.stdout.strip() else None

    try:
        qa, wb = fixture.qa, fixture.wb
        archive_settings = qa.client.put(
            "/live/v2/settings/archive", headers=qa.owner,
            json={"revision":wb.provider_settings.current.revision,"keep_original_caf":True},
        )
        assert archive_settings.status_code == 200, archive_settings.json
        qa.enable()
        qa.start(sources=("microphone", "system"))
        lease = qa.session()["lease"]
        ref, _ = qa.event(sid="selected",start=1250,end=5250,text="A32 合成音轨已选范围。")
        qa.window(lease, start=1250, end=5250, ranges=[
            {"quality":"speech","anonymous_group":"g1","start_ms":1250,"end_ms":5250},
        ])
        qa.apply(qa.preview([ref],label="A32 合成称呼"),"a32-select-original-001")
        paths = {}
        with wb.store.read_transaction() as db:
            meeting = wb.store._get(db,"wb_meeting",qa.mid)
            for row in meeting["recordings"]:
                paths[row["source"]] = wb.writer_for(meeting).path(row["path"])
        for track, path in paths.items():
            path.parent.chmod(0o700)
            native({"command":"write","directory":str(path.parent),"leaf":path.name,"track":track,"endMS":8000})
            for seq, kind, extra in [
                (8,"audio.recording",{"state":"saved","frames_received":384000,"audio_end_ms":8000}),
                (9,"audio.status",{"state":"stopped"}),
            ]:
                qa.call("/internal"+qa.base+"/audio-events",{
                    "meeting_id":qa.mid,"capture_epoch":"track","source":track,"stream_id":track+"-track",
                    "seq":seq,"type":kind,"occurred_at":"2026-12-21T09:00:00Z",**extra,
                }, headers=qa.agent)
        qa.call(qa.base+"/capture/finish",{"capture_epoch":"track","saved":True},headers=qa.speech)
        qa.call(qa.base+"/controls",{"action":"end"})
        for track in paths:
            wb.archive_recording(qa.mid,"track:"+track)
        wb.merge_meeting_audio(qa.mid)
        with wb.store.read_transaction() as db:
            meeting = wb.store._get(db,"wb_meeting",qa.mid)
            mic = next(r for r in meeting["recordings"] if r["source"]=="microphone")
            archive = wb.writer_for(meeting).path(mic["path"])
            mixed = wb.writer_for(meeting).path(meeting["merged_audio"]["path"])
        assert mic["archive_state"]=="saved" and mic["path"].endswith(".m4a") and mixed.is_file()
        assert mic["raw_path"].endswith(".caf") and paths["microphone"].is_file()
        assert mic.get("verified_track_archive"), "ordinary archive did not persist a verified per-track receipt"
        # The representation consumed below comes from the scoped host claim,
        # never from a synthetic request or an invented pathname.
        row = fixture.enroll(fixture.entry(ref,selected=True))["results"][0]
        assert row["state"]=="waiting_vault", row
        scoped = fixture.advance(row)["source"]
        receipt = scoped["representation"]
        assert receipt["recording_id"] == mic["id"] and receipt["source"] == mic["source"], receipt
        assert receipt["sample_rate"] == 48000 and receipt["frames"] == 384000, receipt
        assert scoped["source_range"] == [1250,5250], scoped
        with tempfile.TemporaryDirectory(prefix="vera-a32-native-vault-") as vault:
            evidence = native({"command":"compare","directory":str(archive.parent),"raw":paths["microphone"].name,
                               "archive":archive.name,"merged":mixed.name,"receipt":receipt,"models":models,
                               "vault":vault})
            assert evidence["native_aac_template_sealed"] == bool(models), evidence
            print(json.dumps(evidence,sort_keys=True))
        if models:
            class QuietRequests(WSGIRequestHandler):
                def log_request(self, *args, **kwargs):
                    pass

            class LoopbackThreadedWSGIServer(ThreadedWSGIServer):
                def server_bind(self):
                    # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
                    socketserver.TCPServer.server_bind(self)
                    self.server_name = "127.0.0.1"
                    self.server_port = self.server_address[1]

            server = LoopbackThreadedWSGIServer("127.0.0.1", 0, qa.app, QuietRequests)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory(prefix="vera-a32-api-vault-") as vault:
                    stat = archive.stat()
                    proof = {"directory":str(archive.parent),"leaf":archive.name,"size":stat.st_size,
                             "device":stat.st_dev,"inode":stat.st_ino,"modifiedSeconds":stat.st_mtime_ns//10**9,
                             "modifiedNanoseconds":stat.st_mtime_ns%10**9,"sealedSource":scoped["sealed_source"],
                             "meetingID":scoped["meeting_id"],"segmentID":scoped["segment_id"],
                             "revision":scoped["revision"],"consentVersion":scoped["grant"],
                             "startMS":scoped["source_range"][0],"endMS":scoped["source_range"][1],
                             "graphs":models,"archive":receipt}
                    common = {"port":server.server_port,"agent":qa.agent["Authorization"].removeprefix("Bearer "),
                              "vaultToken":fixture.vault_headers["X-Vera-Speaker-Vault-Token"],"root":vault,
                              "project":str(uuid.uuid4()),"owner":str(uuid.uuid4()),"domain":str(uuid.uuid4()),
                              "model":"4A0EC032-5346-4F00-B032-000000004802","profile":row["profile_id"],
                              "sample":row["sample_id"],"physicalVersion":row["sample_version"],
                              "verify":False}
                    def native_status(command):
                        return subprocess.run([vault_executable], input=json.dumps(command), timeout=25, check=True,
                                              text=True,stdout=subprocess.PIPE).stdout.strip()
                    assert native_status({**common,"operation":"store","create":True,"sampleVersion":row["sample_version"],
                                          "selected":proof}) == "active"
                    assert fixture.lookup(row)["state"] == "active"
                    assert [p.stat().st_size for p in Path(vault).rglob("*.vsc")] == [1052]
                    fixture.controller.remove_source(fixture.owner,row["sample_id"],
                                                     SourceWithdrawal(expected_sample_version=row["sample_version"]))
                    assert fixture.lookup(row)["state"] == "cleanup_pending"
                    assert native_status({**common,"operation":"remove","create":False,
                                          "sampleVersion":row["sample_version"]+1}) == "removed"
                    assert not list(Path(vault).rglob("*.vsc"))
                    print("PASS: actual archived mono AAC selection -> authenticated native store -> revoke -> durable removal.")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main(sys.argv[1],sys.argv[2],sys.argv[3] if len(sys.argv)>3 else None)
