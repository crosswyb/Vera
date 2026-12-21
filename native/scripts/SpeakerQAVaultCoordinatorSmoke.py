"""Native QA coordinator with the real isolated backend, without AppKit."""
import json
from pathlib import Path
import secrets
import select
import shutil
import stat
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler, Request


def private_dir(path):
    path.mkdir(mode=0o700)


def main(executable, backend, models=None):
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
               "PATH":"/usr/bin:/bin:/usr/sbin:/sbin"}
        for step in ("init","fixture"):
            subprocess.run([sys.executable,str(adapter),step,*args],env=env,stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE,check=True,timeout=45)
        fixture = json.loads((workspace / "fixture-receipt.json").read_text())
        mid = fixture["cases"]["archived"]
        token = secrets.token_urlsafe(32)
        server = subprocess.Popen([sys.executable,str(adapter),"serve",*args,"--port","0","--desktop","--audio"],
                                  env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
        children.append(server)
        server.stdin.write(token + "\n")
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
            process = subprocess.Popen([executable],env=env,stdin=subprocess.PIPE,text=True)
            children.append(process)
            process.stdin.write(json.dumps({"workspace":str(workspace),"port":ready["port"],
                                          "agent":ready["agent_token"],"token":token}))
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
                time.sleep(0.25)
            raise AssertionError(f"native coordinator did not reach {state}; {counts()}")
        first = start()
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
            # The new process cannot read the prior random in-memory key.
            first.terminate()
            first.wait(timeout=5)
            start()
        else:
            time.sleep(5)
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


if __name__ == "__main__":
    main(*sys.argv[1:])
