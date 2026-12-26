"""Native QA coordinator with the real isolated backend, without AppKit."""
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import stat
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler, Request
from urllib.error import HTTPError


def private_dir(path):
    path.mkdir(mode=0o700)


def main(executable, backend, models=None, *, match=False):
    backend = Path(backend).resolve()
    adapter = backend / "tools" / "speaker_qa_fixture.py"
    revision = subprocess.check_output(["/usr/bin/git", "-C", str(backend), "rev-parse", "HEAD"], text=True).strip()
    suffix = secrets.token_hex(12)
    workspace = Path("/private/tmp") / ("vera-speaker-app-qa-" + suffix)
    authority = workspace.with_name("vera-speaker-authority-qa-" + suffix)
    vault = workspace.with_name("vera-speaker-vault-qa-" + suffix)
    private_dir(workspace)
    children = []
    try:
        for name in ["state", "meetings", "home", "tmp"]:
            private_dir(workspace / name)
        marker = workspace / ".vera-speaker-qa-v1"
        marker.write_text(revision + "\n")
        marker.chmod(0o600)
        if models:
            graph_dir = workspace / "tmp" / "pinned-enrollment"
            private_dir(graph_dir)
            for graph in ("FBank.mlmodelc", "Embedding.mlmodelc"):
                # Require a unique local source. The Swift SHA allowlist is decisive.
                matches = list(Path(models).rglob(graph))
                assert len(matches) == 1, graph
                shutil.copytree(matches[0], graph_dir / graph)
        state = workspace / "state"
        args = ["--state-dir", str(state), "--output-root", str(workspace / "meetings"),
                "--env-file", str(state / "workbench.env")]
        env = {"HOME":str(workspace / "home"),"TMPDIR":str(workspace / "tmp"),
               "VERA_WORKBENCH_STATE_DIR":str(state),"VERA_WORKBENCH_OUTPUT_ROOT":str(workspace / "meetings"),
               "PATH":"/usr/bin:/bin:/usr/sbin:/sbin"}
        for step in ("init","fixture"):
            fixture_args = ["--match-fixture"] if match and step == "fixture" else []
            subprocess.run([sys.executable,str(adapter),step,*args,*fixture_args],env=env,stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE,check=True,timeout=45)
        fixture = json.loads((workspace / "fixture-receipt.json").read_text())
        mid = fixture["cases"]["archived"]
        token = secrets.token_urlsafe(32)
        server = subprocess.Popen([sys.executable,str(adapter),"serve",*args,"--port","0","--desktop","--audio"],
                                  env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
        children.append(server)
        server.stdin.write(token + "\n" + ("match-qa-v1\n" if match else ""))
        server.stdin.close()
        assert select.select([server.stdout],[],[],20)[0], "private backend handshake timed out"
        ready = json.loads(server.stdout.readline())
        assert ready["type"] == "ready"
        opener = build_opener(ProxyHandler({}))
        base = f"http://127.0.0.1:{ready['port']}"
        def call(path, payload=None):
            body = json.dumps(payload).encode() if payload is not None else None
            request = Request(base + path,body,{"Content-Type":"application/json",
                                               "Authorization":"Bearer " + ready["owner_token"]})
            with opener.open(request,timeout=5) as response:
                return json.loads(response.read())
        def start():
            process = subprocess.Popen([executable],env=env,stdin=subprocess.PIPE,text=True,
                                       stdout=subprocess.DEVNULL if models else subprocess.PIPE)
            children.append(process)
            process.stdin.write(json.dumps({"workspace":str(workspace),"port":ready["port"],
                                          "agent":ready["agent_token"],"token":token,"pollMs":50}))
            process.stdin.close()
            return process
        def counts():
            records = call("/live/v2/speaker-profiles")
            assert records["voice_matching"] == "not_validated"
            return records["profiles"][0]["samples"]
        def wait_for(state):
            until = time.monotonic() + 25
            while time.monotonic() < until:
                if counts()[state] == 1:
                    return
                time.sleep(0.02)
            raise AssertionError(f"native coordinator did not reach {state}; {counts()}")
        first = start()
        if match:
            test_match(fixture, call, start, first, wait_for, vault)
            return
        row = call("/live/v2/speaker-profiles/enroll",{"entries":[{
            "meeting_id":mid,"reference":{"segment_id":"qa-track:microphone-qa-track:aac-window","revision":1},
            "expected_attribution_version":1,"expected_authorization_version":1,"selected":True,
            "consent":{"proof_ref":"local-SyntheticHostQA","purposes":["enroll"],
                       "expires_at":int(time.time())+300}}]})["results"][0]
        assert row["state"] == "waiting_vault", row
        if models:
            wait_for("active")
            blobs = list(vault.glob("*/*.vsc"))
            assert len(blobs) == 1 and blobs[0].stat().st_size == 1052
            assert stat.S_IMODE(blobs[0].stat().st_mode) == 0o600
            # Durable removal works after restart even if the isolated QA key is absent.
            first.terminate()
            first.wait(timeout=5)
            pass_file = vault / ".qa-keychain-pass"
            if pass_file.exists():
                pass_file.unlink()
            start()
        else:
            # Count completed polls of this pending store, including the
            # retry limit. A crashed or stalled coordinator cannot pass.
            for _ in range(6):
                assert select.select([first.stdout], [], [], 5)[0], "no pending-store poll"
                assert os.read(first.stdout.fileno(), 1) == b"\x01", "coordinator exited"
            assert counts()["waiting_vault"] == 1 and not vault.exists()
        call("/live/v2/speaker-profiles/samples/" + row["sample_id"] + "/remove",
             {"expected_sample_version":row["sample_version"]})
        wait_for("removed")
        assert not list(vault.glob("*/*.vsc"))
        assert not list(vault.glob("*/*.pending"))
        print("PASS: isolated owner enrollment -> " +
              ("real selected AAC/CoreML and encrypted local storage -> restart without key -> durable removal."
               if models else "no lease/ciphertext without graphs -> direct safe withdrawal."))
    finally:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        for directory in (workspace,authority,vault):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)


def test_match(fixture, call, start, first, wait_inventory, vault):
    """No model, waveform or picked template is supplied by the test client."""
    aid, bid = fixture["cases"]["archived"], fixture["cases"]["match_query"]
    a = {"segment_id":"qa-track:microphone-qa-track:aac-window","revision":1}
    same, unknown = fixture["match_query"]["same"], fixture["match_query"]["other"]
    row = call("/live/v2/speaker-profiles/enroll",{"entries":[{
        "meeting_id":aid,"reference":a,
        "expected_attribution_version":1,"expected_authorization_version":1,
        "selected":True,"environment":"room",
        "consent":{"proof_ref":"local-SyntheticIndependentMatch","purposes":["enroll","match_archived"],
                   "match_meetings":[bid],
                   "expires_at":int(time.time())+300}}]})["results"][0]
    assert row["state"] == "waiting_vault"
    wait_inventory("active")
    assert len(list(vault.glob("*/*.vsc"))) == 1

    path = "/live/v2/meetings/" + bid
    call(path + "/controls",{"action":"end"})
    until = time.monotonic() + 20
    while time.monotonic() < until:
        meeting = call(path + "/snapshot")["meeting"]
        if meeting["state"] == "ended" and any(track.get("archive_state") == "saved" for track in meeting["recordings"]):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("ordinary B end did not publish an AAC track")

    def status():
        return call(path + "/speaker-match/status")
    def request(target, confirm=True):
        return call(path + "/speaker-match/request",{"expected_match_version":status()["match_version"],
                    "reference":target,"confirm_archived_compare":confirm})
    def wait(state):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            result = status()
            if result["state"] == state:
                return result
            time.sleep(0.05)
        raise AssertionError((state,status()["state"]))

    try:
        request(same,False)
    except HTTPError as error:
        assert error.code in (400,404,409)
    else:
        raise AssertionError("A enrollment was mistaken for B match consent")
    raw = call(path + "/transcript")
    task = request(same)
    assert task["state"] == "waiting"
    candidate = wait("suggested")
    assert candidate["display_name"] == "合成归档样本"
    assert call(path + "/transcript") == raw
    call(path + "/speaker-match/withdraw",{"task_id":task["task_id"]})
    assert status()["state"] in ("unavailable","withdrawn","idle","unknown")
    assert request(unknown)["state"] == "waiting"
    assert "display_name" not in wait("unknown")
    first.terminate()
    first.wait(timeout=5)
    second = start()
    # Isolated per-workspace file keychain survives restart for the same QA workspace.
    assert request(same)["state"] == "waiting"
    restarted = wait("suggested")
    assert restarted["display_name"] == "合成归档样本"
    call(path + "/speaker-match/withdraw",{"task_id":restarted["task_id"]})
    # Removing the isolated keychain unlock secret fails closed without overwriting ciphertext.
    second.terminate()
    second.wait(timeout=5)
    (vault / ".qa-keychain-pass").unlink()
    start()
    assert request(same)["state"] == "waiting"
    assert "display_name" not in wait("unknown")
    # Abstention with an unavailable key did not remove or reuse an unreadable sample.
    assert len(list(vault.glob("*/*.vsc"))) == 1
    call("/live/v2/speaker-profiles/samples/" + row["sample_id"] + "/remove",
             {"expected_sample_version":row["sample_version"]})
    wait_inventory("removed")
    assert not list(vault.glob("*/*.vsc"))
    print("PASS: real local A->B comparison, withheld B permission and revocation, no change to raw transcript, "
          "unknown signal, persistent isolated QA keychain across restart, fail-closed unavailable key, and durable withdrawal.")


if __name__ == "__main__":
    args = sys.argv[1:]
    match = bool(args and args[0] == "--match")
    main(*(args[1:] if match else args),match=match)
